"""One attended lesson, no cloud management, no retries. Use only in your own isolated workspace."""
from pathlib import Path
import argparse,os,sys,json,time,re,signal

root=Path(__file__).resolve().parent
W=root/"Web_Platform_v3.6/v3.6.4"
T=root/"Baseline_Template_v3.6/v3.6.4"
D=W/"lesson"

def main():
    if not sys.flags.isolated or not sys.flags.dont_write_bytecode or sys.flags.optimize:
        raise SystemExit("Use python3 -I -B three.py")
    parser=argparse.ArgumentParser()
    parser.add_argument("--manifest",type=Path,required=True)
    parser.add_argument("--sha256",required=True)
    parser.add_argument("--device",required=True)
    parser.add_argument("--dtype",choices=["bfloat16","float16"],required=True)
    parser.add_argument("--grant",required=True)
    parser.add_argument("--fetch",action="store_true")
    parser.add_argument("--seconds",type=int,required=True)
    parser.add_argument("--approve-one-load-three-generations",action="store_true",required=True)
    args=parser.parse_args()
    if sys.platform!="linux" or not 150<=args.seconds<=600 or not re.fullmatch("[a-f0-9]{20,48}",args.grant):
        raise SystemExit("Linux, 150-600s and fresh grant required")
    os.umask(0o077)
    deadline=time.monotonic()+args.seconds-10
    signal.alarm(args.seconds)
    for k in list(os.environ):
        if k.upper().startswith(("UTT_","AUP_","HF_","HUGGING","TRANSFORMERS_","JUPYTER","PYTHON","PIP_","GIT_","AWS_","AZURE_","OPENAI_")) or k.upper().endswith(("_SECRET","_PASSWORD","_TOKEN","_KEY","_PROXY")):
            del os.environ[k]
    os.environ.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",PYTHONDONTWRITEBYTECODE="1",NO_PROXY="*")
    os.chdir(W)
    sys.path[:0]=[str(W),str(T)]
    import transformers,torch,coverage,pytest
    from playwright.sync_api import sync_playwright
    from lesson.service import check,Selector,save,validate,sha
    from lesson.browser import run
    from lesson.evidence import collect
    from backend.workspace_model import GPU
    plan=json.loads((D/'study.json').read_bytes())
    validate(plan)
    raw=args.manifest.resolve().read_bytes() if args.manifest.is_absolute() else (root/args.manifest).read_bytes()
    check(sha(raw)==args.sha256,"manifest")
    project = root/"project.json"
    if project.exists() or "project_sha256" in json.loads(raw):
        from backend.own_project import materialize
        plan=materialize(json.loads(project.read_bytes()),D,json.loads(raw)["project_sha256"],plan)
        validate(plan)
    check(torch.cuda.is_available() and torch.cuda.device_count()==1,"gpu")
    props=torch.cuda.get_device_properties(0)
    print("ACTUAL",props.name,props.total_memory,flush=True)
    check(props.name==args.device,"device")
    with sync_playwright() as pw:
        b=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
        print("BROWSER",b.version,flush=True)
        b.close()
    with (Path.home()/(".utt_three_"+args.grant)).open("x") as f:
        f.write("used")
    out=root/"lesson-result"
    out.mkdir()
    model_dir=root/"model-temp"
    model_dir.mkdir()
    from backend.deploy_memory import on_device
    from functools import partial
    memory_plan=json.loads(raw).get("memory_plan")
    guard=partial(on_device,memory_plan) if memory_plan is not None else None
    gpu=GPU(model_dir,raw,args.sha256,args.device,args.dtype,args.fetch,memory_guard=guard)
    save(out/"device.json",dict(simulated=False,model=gpu.model,commit=gpu.revision,manifest=gpu.manifest,
        name=gpu.device,dtype=gpu.dtype,torch=torch.__version__,transformers=transformers.__version__,
        pytest=pytest.__version__,coverage=coverage.__version__,memory=props.total_memory,
        params=sum(p.numel() for p in gpu.net.parameters()),load_count=1))
    run(Selector(gpu),out,deadline,plan)
    collect(out,plan)

if __name__=="__main__":
    main()
