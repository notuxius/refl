import os
from pathlib import Path
import re
from runpy import run_path

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
)

root = Path(SPECPATH)
version = run_path(str(root / 'shelf_version.py'))['__version__']
# Windows stores four numbers in the fixed resource and the full SemVer string in the text fields.
core_version = version.split('+')[0].split('-')[0]
windows_version = (*map(int, core_version.split('.')), 0)
metadata = VSVersionInfo(
    FixedFileInfo(filevers=windows_version, prodvers=windows_version),
    [StringFileInfo([StringTable('040904B0', [
        StringStruct('ProductName', 'Relf'),
        StringStruct('FileDescription', 'Relf'),
        StringStruct('FileVersion', version),
        StringStruct('ProductVersion', version),
    ])]), VarFileInfo([VarStruct('Translation', [0x0409, 1200])])],
)

data = [
    (str(root / 'assets'), 'assets'), (str(root / 'locales' / '*.json'), 'locales'),
    (str(root / 'replace_relf.ps1'), '.'),
]
topic = os.environ.get('RELF_UPDATE_TOPIC')
if topic:
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', topic):
        raise ValueError('RELF_UPDATE_TOPIC must be an ntfy topic name')
    topic_file = Path(workpath) / 'relf-update-topic.txt'
    topic_file.write_text(topic, encoding='utf-8')
    data.append((str(topic_file), '.'))

app = Analysis([str(root / 'relf_ui.pyw')], datas=data)
exe = EXE(
    PYZ(app.pure), app.scripts, app.binaries, app.datas, [],
    name='Relf', console=False, icon=str(root / 'assets' / 'relf.ico'), version=metadata,
)
