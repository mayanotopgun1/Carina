"""Agent3 owns failure classification, contract repair, and executable testing."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Any, Mapping
from Carina_A.carina_a.llm import LLMError
from Carina_A.carina_a.testing import SpecTester
ROOT=Path(__file__).resolve().parent
PROMPT=ROOT/"prompt/system.txt"; CLASSIFY_SCHEMA=ROOT/"prompt/classify_schema.json"; CONTRACT_SCHEMA=ROOT.parent/"Agent2_SpecGen"/"prompt/schema.json"

def _read(path):
    try:return path.read_text(encoding="utf-8").strip()
    except OSError as exc:raise LLMError(f"Agent3 resource unavailable: {path}: {exc}") from exc

def _ctx(raw):
    def get(k,d=""):
        x=raw.get(k,d); return str(x) if isinstance(x,Path) else x
    return {"function_id":str(get("function_id",get("id",get("name","function")))),"function_name":str(get("function_name",get("name","function"))),"path":str(get("path","")),"signature":str(get("signature","")),"source":str(get("source","")),"body":str(get("body",""))}

class DecisionAgent:
    name="Agent3_TestGen"
    def __init__(self,client:Any): self.client=client
    def classify(self,function:Mapping[str,Any],intent:Mapping[str,Any],contract:Mapping[str,Any],diagnostics:Mapping[str,Any])->dict:
        ctx=_ctx(function); old=[str(x.get("id")) for x in contract.get("obligation_map",[]) if isinstance(x,dict) and x.get("id")]
        schema=json.loads(_read(CLASSIFY_SCHEMA)); payload={"task":"Classify Frama-C failure conservatively.","function":dict(function),"intent":intent,"contract":contract,"diagnostics":diagnostics,"preserve_obligation_ids":old}
        def validate(v):
            if v.get("classification") not in {"CONTRACT_ERROR","IMPLEMENTATION_ERROR","UNRESOLVED"}: raise ValueError("invalid classification")
            kept={str(x.get("id")) if isinstance(x,dict) else str(x) for x in v.get("preserve_obligations",[])}
            if not set(old).issubset(kept): raise ValueError("classification dropped obligations")
            if not v.get("evidence"): raise ValueError("classification requires evidence")
        return self.client.complete_json("agent3-classify",ctx["function_id"],_read(PROMPT),payload,validate,schema)
    def repair(self,function:Mapping[str,Any],intent:Mapping[str,Any],contract:Mapping[str,Any],classification:Mapping[str,Any],diagnostics:Mapping[str,Any])->dict:
        ctx=_ctx(function); schema=json.loads(_read(CONTRACT_SCHEMA)); old={str(x.get("id")) for x in contract.get("obligation_map",[]) if isinstance(x,dict) and x.get("id")}; payload={"task":"Repair only ACSL syntax/type/model defects and preserve semantic intent.","function_interface":{k:ctx[k] for k in ("function_id","function_name","signature")},"intent":intent,"current_contract":contract,"classification":classification,"diagnostics":diagnostics,"preserved_obligation_ids":sorted(old)}
        def validate(v):
            if v.get("function_id")!=ctx["function_id"]: raise ValueError("function_id mismatch")
            if any(k in v for k in ("body","source","source_text","implementation","code","function_body")): raise ValueError("implementation leaked")
            if not isinstance(v.get("obligation_map"),list) or not str(v.get("acsl","")).strip(): raise ValueError("invalid repaired contract")
            kept={str(x) for x in v.get("preserved_obligation_ids",[])}
            if not old.issubset(kept): raise ValueError("repair dropped obligation IDs")
            if not isinstance(v.get("repair_changes"),list): raise ValueError("repair_changes required")
        return self.client.complete_json("agent3-repair",ctx["function_id"],_read(PROMPT),payload,validate,None)
    def tests(self,function:Mapping[str,Any],intent:Mapping[str,Any],contract:Mapping[str,Any],verification:Mapping[str,Any],out_dir:Path,sut_root:Path)->dict:
        return SpecTester(self.client,out_dir=out_dir,sut_root=sut_root,prompt_path=PROMPT).run(function,intent,contract,verification)
