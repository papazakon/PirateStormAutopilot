"""On-demand checks of public game resources. No account or game connection."""
import json
import struct
import sys
import syslog
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

ROOT = 'https://pirates-825.bpsecure.com/'


def fetch(path, limit):
    start = time.monotonic()
    info = {}
    data = b''
    try:
        with urllib.request.urlopen(ROOT+path, timeout=6) as response:
            data = response.read(limit+1)
            info.update(http=response.status, size=len(data))
            if len(data)>limit:
                data = b''
                info['error'] = 'oversized'
    except urllib.error.HTTPError as error:
        info.update(http=error.code)
    except OSError as error:
        info.update(error=type(error).__name__)
    info['ms'] = round((time.monotonic()-start)*1000)
    return info, data


def check(ids):
    meta, raw = fetch('l10n/ru/general.xml',8000000)
    names = {}
    if raw:
        try:
            for section in ET.fromstring(raw):
                if section.get('name') == 'item.misc':
                    names = {r.get('name'):''.join(r.itertext()).strip() for r in section}
        except ET.ParseError:
            meta['error'] = 'xml'
    for ident in ids:
        row = dict(id=ident, locale=meta, named=bool(names.get(str(ident))),
                   described=bool(names.get('detail.'+str(ident))))
        for size in ('small','big'):
            info, raw = fetch(f'img/icons/misc/{size}/{ident}.png', 500000)
            if raw.startswith(b'\x89PNG\r\n\x1a\n') and len(raw)>=24:
                info['dimensions'] = struct.unpack_from('>II',raw,16)
            elif raw:
                info['error'] = 'invalid_png'
            row[size] = info
        line = json.dumps(row)
        syslog.syslog(syslog.LOG_INFO, line)
        print(line,flush=True)


if __name__ == '__main__':
    ids = list(dict.fromkeys(map(int,sys.argv[1:])))
    if not 1<=len(ids)<=20 or not all(1<=n<=255 for n in ids):
        sys.exit('Specify 1 to 20 numeric item IDs (1..255)')
    syslog.openlog('ps-item-cdn')
    check(ids)
