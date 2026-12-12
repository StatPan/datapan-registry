#!/usr/bin/env python3
"""Generate the static, manifest-bound eight-shard Health execution plan."""
import hashlib, json, pathlib, sys
from urllib.parse import urlsplit
from health_probe_endpoint import ssis_resource_uses_native_v2
from release_admission_receipts import health_plan_manifest_binding

ROOT=pathlib.Path("."); POLICY=ROOT/"policy/health-runtime-observation-selection.json"; REGISTRY=ROOT/"data/data-go-kr.registry.json"; MANIFEST=ROOT/"manifest.json"; OUTPUT=ROOT/"reports/health-runtime-observation-plan.v1.json"; VERSION_DECISION="reports/release-version-decision.json"
def dump(v): return json.dumps(v,ensure_ascii=False,indent=2)+"\n"
def sha(b): return hashlib.sha256(b).hexdigest()
def key(fields):
 b=bytearray()
 for f in fields: x=f.encode(); b.extend(f"{len(x)}:".encode()); b.extend(x)
 return sha(bytes(b))
def build():
 p=json.loads(POLICY.read_text()); r=json.loads(REGISTRY.read_text()); m=json.loads(MANIFEST.read_text())
 by={}
 for d in r:
  for o in d.get("operations",[]):
   by.setdefault((d["id"],o["name"]),[]).append((d,o))
 members=[]
 for s in p["members"]:
  matches=by.get((s["dataset_id"],s["operation_name"]),[])
  if len(matches)!=1: raise ValueError("selected operation must resolve exactly once")
  d,o=matches[0]
  endpoint=o.get("endpoint", "")
  seq=str(o["source"]["raw"]["operation_seq"])
  if s["operation_id"]=="hrop-00000008":
   # Keep the source route on retained v1 plans, but only admit the reviewed
   # raw identity when a snapshot declares the replacement operation.
   ssis_resource_uses_native_v2(d["id"],seq,endpoint)
  u=urlsplit(endpoint)
  if u.hostname!="apis.data.go.kr" or not u.path or u.query or u.username or u.password: raise ValueError("selected endpoint is not an allowlisted host/path")
  names={str(x.get("name", "")).lower() for x in o.get("request_params",[])}
  if not {"servicekey","pageno","numofrows"}.issubset(names): raise ValueError("selected operation lacks safe contract")
  cli=key([d["provider"],d["id"],o["name"],"data_go_kr_gateway",u.hostname,u.path])
  members.append({"operation_id":s["operation_id"],"dataset_id":d["id"],"operation_name":o["name"],"upstream_operation_seq":seq,"cli_operation_key":cli,"endpoint":{"host":u.hostname,"path":u.path},"credential_requirement":{"required":True,"type":"service_key","scope":"operation"},"execution":p["execution"]})
 if len(members)!=8 or len({x["operation_id"] for x in members})!=8: raise ValueError("selection must have eight unique members")
 shards=[]
 for i,x in enumerate(members):
  digest=sha(json.dumps([x],sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()); shards.append({"index":i,"operation_count":1,"membership_digest":digest,"members":[x]})
 return {"schema_version":"datapan.health-runtime-observation-plan.v1","generated_at":p["generated_at"],"authority":"datapan-registry","registry_revision":p["registry_revision"],"source_registry":{"path":REGISTRY.as_posix(),"sha256":sha(REGISTRY.read_bytes())},"manifest_binding":{"path":MANIFEST.as_posix(),"sha256":health_plan_manifest_binding(m),"excluded_fields":["bytes","sha256"]},"selection_policy":{"path":POLICY.as_posix(),"sha256":sha(POLICY.read_bytes()),"selection_id":p["selection_id"]},"summary":{"shards":8,"members":8},"shards":shards}
def main():
 try:
  expected=dump(build())
  if "--check" in sys.argv:
   if not OUTPUT.is_file() or OUTPUT.read_text()!=expected: raise ValueError("generated plan drift")
  else: OUTPUT.write_text(expected)
  print("ok health runtime observation plan (shards=8, members=8)")
 except Exception as e: print(f"FAIL health runtime observation plan: {e}",file=sys.stderr); return 1
 return 0
if __name__=="__main__": raise SystemExit(main())
