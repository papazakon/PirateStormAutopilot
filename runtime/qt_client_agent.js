let pending = null;
let running = false;
let webView = null;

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
const viewPage = new NativeFunction(
  web.getExportByName('?page@QWebEngineView@@QEBAPEAVQWebEnginePage@@XZ'),
  'pointer', ['pointer']);
const runJavaScript = new NativeFunction(
  web.getExportByName('?runJavaScript@QWebEnginePage@@QEAAXAEBVQString@@@Z'),
  'void', ['pointer', 'pointer']);
const eventAddress = web.getExportByName(
  '?event@QWebEngineView@@MEAA_NPEAVQEvent@@@Z');

function findWebView() {
  const result = Memory.alloc(16);
  result.writeByteArray(new Uint8Array(16));
  allWidgets(result);
  const data = result.readPointer();
  const begin = data.add(8).readU32();
  const end = data.add(12).readU32();
  const className = Memory.allocUtf8String('QWebEngineView');
  for (let index = begin; index < end; index++) {
    const widget = data.add(16 + index * Process.pointerSize).readPointer();
    if (!widget.isNull() && inherits(widget, className)) return widget;
  }
  throw new Error('QWebEngineView not found');
}

Interceptor.attach(eventAddress, {
  onEnter(args) {
    if (pending === null || running || webView === null ||
        !args[0].equals(webView)) return;
    running = true;
    const request = pending;
    pending = null;
    try {
      const page = viewPage(args[0]);
      if (page.isNull()) throw new Error('QWebEnginePage is null');
      const text = Memory.allocUtf8String(request.source);
      const value = Memory.alloc(16);
      qstringCtor(value, text);
      try {
        runJavaScript(page, value);
      } finally {
        qstringDtor(value);
      }
      send({kind: 'executed', requestId: request.id});
    } catch (error) {
      send({kind: 'error', requestId: request.id, error: String(error)});
    } finally {
      running = false;
    }
  }
});

rpc.exports = {
  run(requestId, source) {
    if (pending !== null || running) throw new Error('JavaScript request already pending');
    if (webView === null) webView = findWebView();
    pending = {id: Number(requestId), source: String(source)};
    const event = malloc(64);
    if (event.isNull()) throw new Error('QEvent allocation failed');
    eventCtor(event, 1000);
    postEvent(webView, event, 0);
    return true;
  },
  status() {
    return {ready: true, pending: pending !== null, running: running};
  }
};

send({kind: 'ready'});
