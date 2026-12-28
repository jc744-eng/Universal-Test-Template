"""Reproducible bundle from the explicit paired source list, without any run directories."""
import hashlib, json
import sys
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

root=Path(__file__).resolve().parent
w='Web_Platform_v3.6/v3.6.4/'
t='Baseline_Template_v3.6/v3.6.4/'
sha=lambda b:hashlib.sha256(b).hexdigest()

def read(name):
    path=root/name
    if not (path.resolve()==path and path.is_relative_to(root) and path.stat().st_nlink==1):
        raise ValueError(name)
    return path.read_bytes()

def pack(target, names):
    with ZipFile(target,'x') as z:
        for n in sorted(names):
            entry=ZipInfo(n)
            entry.create_system=3
            entry.external_attr=0o100644<<16
            z.writestr(entry,read(n),compress_type=ZIP_DEFLATED)
    with ZipFile(target) as z:
        assert z.namelist()==sorted(set(names)) and all(z.read(n)==read(n) for n in names)
    print(target.name,len(names),sha(target.read_bytes()))

if __name__=='__main__':
    names=read('deploy_sources.txt').decode().splitlines()
    for name in names:
        if name.endswith('.py'):
            compile(read(name),name,'exec')
    engine=root/w/'deployment/engine.zip'
    engine.parent.mkdir(exist_ok=True)
    if sys.argv[1]=='engine':
        pack(engine,[n for n in names if (n in {'three.py','deploy.py'} or n.startswith(('third_party/',w+'backend/',w+'integrations/',w+'frontend/dist/',w+'lesson/',t+'utt/')) or
             n.startswith(t) and '/' not in n[len(t):] and not n.endswith('.ipynb')) and n not in {w+'backend/deploy_hash.py',w+'lesson/test_flow.py',w+'lesson/test_deploy_full.py',w+'lesson/test_project.py'}])
        sample=json.loads(read('qwen-small.json'))
        examples=[dict(repo=sample['repo'],ref=sample['commit'])]
        examples.extend(dict(repo=x['repository_id'],ref='main') for x in json.loads(read(t+'model_catalog_v350.json'))['models'])
        (root/w/'backend/deploy_hash.py').write_text(
            f'ENGINE = "{sha(engine.read_bytes())}"\nLAUNCHER = "{sha(read(w+"backend/deploy_notebook.py"))}"\nEXAMPLES = {ascii(examples)}\n',encoding='ascii')
    else:
        pack(root.parent/sys.argv[1],names+['deploy_sources.txt',w+'deployment/engine.zip',w+'backend/deploy_hash.py'])
