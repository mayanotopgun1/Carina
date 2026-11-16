from __future__ import annotations
import argparse, json
from pathlib import Path
from .pipeline import DEFAULT_SUT, run_pipeline, write_report

def main() -> int:
    p=argparse.ArgumentParser(prog="carina-a",description="Carina_A: Kimi-backed intention-aware specification inference and specification-guided testing")
    sub=p.add_subparsers(dest="command")
    a=sub.add_parser("analyze",help="run Agent1 -> Agent2 -> Frama-C -> Agent3")
    a.add_argument("--sut",type=Path,default=DEFAULT_SUT)
    a.add_argument("--requirements",type=Path,default=None,help="legacy compatibility argument; ignored while requirements mode is disabled")
    a.add_argument("--out",type=Path,default=Path(__file__).resolve().parents[1]/"runs/latest")
    a.add_argument("--frama-c-cmd",default=None,help="override Frama-C wrapper; supports {file}/{function}/{report}")
    a.add_argument("--function",dest="function_ids",action="append",help="analyze selected function ID or name; repeat for a small auditable run")
    a.add_argument("--include-root",dest="include_roots",action="append",help="additional header/dependency root used for explicit type/macro resolution; repeatable")
    args=p.parse_args()
    if args.command in (None,"analyze"):
        if not args.sut.exists(): p.error(f"SUT does not exist: {args.sut}")
        result=run_pipeline(args.sut,args.requirements,args.out,use_llm=True,frama_c_cmd=args.frama_c_cmd,function_ids=args.function_ids,include_roots=args.include_roots)
        result_path,intent_path=write_report(result,args.out)
        fc=result.verification.get("frama_c",{}); fr=result.stages.get("frama_c",[])
        print(json.dumps({"tool":result.metadata,"result_json":str(result_path),"intent_file":str(intent_path),"debug_dir":str(args.out/".debug"),"findings":len(result.findings),"classifications":{k:sum(f.get("classification")==k for f in result.findings) for k in ("OMG","MAYA","CONTRACT_ERROR","UNRESOLVED")},"specification_coverage":result.coverage,"frama_c":{"status":fc.get("status"),"command_source":fc.get("command_source"),"units":len(fr),"proved":sum(x.get("status")=="proved" for x in fr),"unproved":sum(x.get("status") not in {"proved","unavailable"} for x in fr)}} ,ensure_ascii=False,indent=2))
        return 0 if result.metadata.get("run_status") == "complete" else 1
    p.error("unknown command"); return 2
