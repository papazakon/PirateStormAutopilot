let pending = null;

const core = Process.getModuleByName('Qt5Core.dll');
const widgets = Process.getModuleByName('Qt5Widgets.dll');
const web = Process.getModuleByName('Qt5WebEngineWidgets.dll');
const crt = Process.getModuleByName('ucrtbase.dll');
const malloc = new NativeFunction(crt.getExportByName('malloc'), 'pointer', ['ulong']);
const allWidgets = new NativeFunction(
  widgets.getExportByName('?allWidgets@QApplication@@SA?AV?$QList@PEAVQWidget@@@@XZ'),
  'void', ['pointer']);
const inherits = new NativeFunction(
  core.getExportByName('?inherits@QObject@@QEBA_NPEBD@Z'),
  'bool', ['pointer', 'pointer']);
let widgetVisible = null;
try {
  widgetVisible = new NativeFunction(
    widgets.getExportByName('?isVisible@QWidget@@QEBA_NXZ'),
    'bool', ['pointer']);
} catch (_) {}
const eventCtor = new NativeFunction(
  core.getExportByName('??0QEvent@@QEAA@W4Type@0@@Z'),
  'void', ['pointer', 'int']);
const postEvent = new NativeFunction(
  core.getExportByName('?postEvent@QCoreApplication@@SAXPEAVQObject@@PEAVQEvent@@H@Z'),
  'void', ['pointer', 'pointer', 'int']);
const qstringCtor = new NativeFunction(
  core.getExportByName('??0QString@@QEAA@PEBD@Z'), 'void', ['pointer', 'pointer']);
const qstringDtor = new NativeFunction(
  core.getExportByName('??1QString@@QEAA@XZ'), 'void', ['pointer']);
const qbytearrayDtor = new NativeFunction(
  core.getExportByName('??1QByteArray@@QEAA@XZ'), 'void', ['pointer']);
const viewTitle = new NativeFunction(
  web.getExportByName('?title@QWebEngineView@@QEBA?AVQString@@XZ'),
  'void', ['pointer', 'pointer']);
const qstringToUtf8 = new NativeFunction(
  core.getExportByName('?toUtf8@QString@@QEBA?AVQByteArray@@XZ'),
  'void', ['pointer', 'pointer']);
const qbytearrayData = new NativeFunction(
  core.getExportByName('?constData@QByteArray@@QEBAPEBDXZ'),
  'pointer', ['pointer']);
const viewPage = new NativeFunction(
  web.getExportByName('?page@QWebEngineView@@QEBAPEAVQWebEnginePage@@XZ'),
  'pointer', ['pointer']);
const runJavaScript = new NativeFunction(
  web.getExportByName('?runJavaScript@QWebEnginePage@@QEAAXAEBVQString@@@Z'),
  'void', ['pointer', 'pointer']);
const eventAddress = web.getExportByName(
  '?event@QWebEngineView@@MEAA_NPEAVQEvent@@@Z');
let pageTitleChangedAddress = null;
try {
  pageTitleChangedAddress = web.getExportByName(
    '?titleChanged@QWebEnginePage@@QEAAXAEBVQString@@@Z');
} catch (_) {}

function findWebViews() {
  const result = Memory.alloc(16);
  result.writeByteArray(new Uint8Array(16));
  allWidgets(result);
  const data = result.readPointer();
  const begin = data.add(8).readU32();
  const end = data.add(12).readU32();
  const className = Memory.allocUtf8String('QWebEngineView');
  const found = [];
  const visible = [];
  for (let index = begin; index < end; index++) {
    const widget = data.add(16 + index * Process.pointerSize).readPointer();
    if (!widget.isNull() && inherits(widget, className)) {
      found.push(widget);
      if (widgetVisible === null || widgetVisible(widget)) visible.push(widget);
    }
  }
  if (found.length === 0) throw new Error('QWebEngineView not found');
  return visible.length ? visible : found;
}

function readTitle(view) {
  const stringValue = Memory.alloc(16);
  stringValue.writeByteArray(new Uint8Array(16));
  viewTitle(view, stringValue);
  const bytes = Memory.alloc(16);
  bytes.writeByteArray(new Uint8Array(16));
  qstringToUtf8(stringValue, bytes);
  try {
    const data = qbytearrayData(bytes);
    return data.isNull() ? '' : data.readUtf8String();
  } finally {
    qbytearrayDtor(bytes);
    qstringDtor(stringValue);
  }
}

function readQString(value) {
  const bytes = Memory.alloc(16);
  bytes.writeByteArray(new Uint8Array(16));
  qstringToUtf8(value, bytes);
  try {
    const data = qbytearrayData(bytes);
    return data.isNull() ? '' : data.readUtf8String();
  } finally {
    qbytearrayDtor(bytes);
  }
}

function finishResult(request, value) {
  if (pending !== request || !value.startsWith(request.marker)) return false;
  const result = value.slice(request.marker.length);
  pending = null;
  if (result.startsWith('ERROR:')) {
    send({kind: 'error', requestId: request.id, error: result.slice(6)});
  } else {
    send({kind: 'executed', requestId: request.id, result: result,
          views: request.views.length});
  }
  return true;
}

function pollResult(request, attempt) {
  if (pending !== request) return;
  for (const view of request.pointers) {
    const title = readTitle(view);
    if (finishResult(request, title)) return;
  }
  if (attempt >= 100) {
    pending = null;
    send({kind: 'error', requestId: request.id,
          error: 'JavaScript result timeout|views=' + request.views.length +
            '|runs=' + request.successes +
            '|title_events=' + request.titleEvents});
    return;
  }
  setTimeout(() => pollResult(request, attempt + 1), 20);
}

if (pageTitleChangedAddress !== null) {
  Interceptor.attach(pageTitleChangedAddress, {
    onEnter(args) {
      const request = pending;
      if (request === null) return;
      request.titleEvents += 1;
      try { finishResult(request, readQString(args[1])); } catch (_) {}
    }
  });
}

Interceptor.attach(eventAddress, {
  onEnter(args) {
    if (pending === null) return;
    const key = args[0].toString();
    const index = pending.views.indexOf(key);
    if (index < 0 || pending.done.has(key)) return;
    pending.done.add(key);
    const request = pending;
    try {
      const page = viewPage(args[0]);
      if (page.isNull()) throw new Error('QWebEnginePage is null');
      const expression = request.source.trim().replace(/;+\s*$/, '');
      const wrapped = `(() => {
        const marker = ${JSON.stringify(request.marker)};
        const previousTitle = document.title;
        try {
          const result = (${expression});
          document.title = marker + String(result);
        } catch (error) {
          document.title = marker + 'ERROR:' + String(error);
        }
        setTimeout(() => {
          if (document.title.startsWith(marker)) document.title = previousTitle;
        }, 2500);
      })()`;
      const text = Memory.allocUtf8String(wrapped);
      const value = Memory.alloc(16);
      qstringCtor(value, text);
      try {
        runJavaScript(page, value);
      } finally {
        qstringDtor(value);
      }
      request.successes += 1;
    } catch (error) {
      request.errors.push(String(error));
    } finally {
      if (request.done.size === request.views.length) {
        if (request.successes > 0) {
          pollResult(request, 0);
        } else {
          pending = null;
          send({kind: 'error', requestId: request.id,
                error: request.errors.join('; ') || 'JavaScript failed'});
        }
      }
    }
  }
});

rpc.exports = {
  run(requestId, source) {
    if (pending !== null) throw new Error('JavaScript request already pending');
    const views = findWebViews();
    pending = {id: Number(requestId), source: String(source),
               marker: `__PSRPC_${Number(requestId)}_${Date.now()}__`,
               pointers: views,
               views: views.map(view => view.toString()), done: new Set(),
               successes: 0, titleEvents: 0, errors: []};
    for (const view of views) {
      const event = malloc(64);
      if (event.isNull()) throw new Error('QEvent allocation failed');
      eventCtor(event, 1000);
      postEvent(view, event, 0);
    }
    return true;
  },
  status() {
    return {ready: true, pending: pending !== null};
  }
};

send({kind: 'ready'});
