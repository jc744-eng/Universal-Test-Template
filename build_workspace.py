"""Build the dedicated workspace executable from a clean, paired source tree."""
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parent
WEB = ROOT/"Web_Platform_v3.6/v3.6.4"
TEMPLATE = ROOT/"Baseline_Template_v3.6/v3.6.4"
DIST = WEB/"frontend/dist"


def safe(path):
    for parent in (path,*path.parents):
        if getattr(parent.lstat(),"st_file_attributes",0)&1024 or parent.is_symlink():
            raise ValueError("Unexpected file link")
        if parent==ROOT:
            break
    if ROOT not in path.parents or not path.is_file() or path.stat().st_nlink!=1:
        raise ValueError("Unexpected source")
    return path.read_bytes()


def collect():
    files={"__main__.py":safe(WEB/"workspace.py"),
           "project_runner.py":safe(TEMPLATE/"project_runner.py"),
           "workspace.html":safe(DIST/"workspace.html"),
           "VUE-LICENSE.txt":safe(ROOT/"third_party/vue.txt")}
    for name in ("__init__","workspace_model","workspace_site","deploy_spec"):
        path=f"backend/{name}.py"
        files[path]=safe(WEB/path)
    for p in sorted((TEMPLATE/"utt").glob("*.py")):
        files["utt/"+p.name]=safe(p)
    for name in re.findall(rb'"\./(assets/[\w.-]+\.(?:css|js))"',files["workspace.html"]):
        files[name.decode()]=safe(DIST/name.decode())
    return files


def archive(target,files):
    with zipfile.ZipFile(target,"x") as z:
        for name,body in sorted(files.items()):
            info=zipfile.ZipInfo(name)
            info.create_system=3
            info.external_attr=0o100644<<16
            z.writestr(info,body,compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(target) as z:
        if z.namelist()!=sorted(files) or any(z.read(k)!=v for k,v in files.items()):
            raise ValueError("Archive verification failed")


if __name__=="__main__":
    archive(ROOT/"workspace.pyz",collect())
