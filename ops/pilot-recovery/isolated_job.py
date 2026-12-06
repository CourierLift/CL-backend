"""Private rehearsal only; disposable PG16, synthetic proof, test-only S3 prefix."""
import argparse, base64, hashlib, io, json, os, re, subprocess, sys, tarfile, tempfile, uuid
from datetime import datetime, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from PIL import Image
import boto3
from scripts import postgres_cutover as cut, recovery_artifacts as art
OWNER = os.environ["DRILL_ACCOUNT"]
if not re.fullmatch(r"[0-9]{12}",OWNER): raise ValueError("invalid account")
B = "courierlifts-pilot-recovery-"+OWNER+"-us-west-2"
P = "isolated-test/scheduled-v1/"
BINS = "/usr/lib/postgresql/16/bin"
def sha(b): return hashlib.sha256(b).hexdigest()
def put(c,key,data):
    response=c.put_object(Bucket=B,ExpectedBucketOwner=OWNER,Key=key,Body=data,IfNoneMatch="*",ServerSideEncryption="AES256",ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode())
    version=response.get("VersionId")
    if not version or version=="null": raise ValueError("unversioned object")
    body=c.get_object(Bucket=B,ExpectedBucketOwner=OWNER,Key=key,VersionId=version)["Body"]
    try: valid=body.read(len(data)+1)==data
    finally: body.close()
    if not valid: raise ValueError("readback mismatch")
    return version
def writer(c, d, bins=BINS, age="age"):
    import test_postgres_cutover as fixture
    # Synthetic fixture only. Never inherit the application's database or storage settings.
    im=Image.new("RGB",(160,80),(232,100,20)); out=io.BytesIO(); im.save(out,format="PNG"); fixture.PHOTO=out.getvalue()
    src,photos=fixture.source_factory.__wrapped__(d)(current=True,history=True)
    bundle=d/"fixture"; cut.snapshot(src,photos,bundle)
    def pg(cmd,*args):
        subprocess.run([str(Path(bins)/cmd),*map(str,args)],check=True,capture_output=True,timeout=180)
    pg("initdb","-D",d/"pg","-U","rehearsal","--auth=trust","--no-locale","--encoding=UTF8")
    with (d/"pg/postgresql.conf").open("a") as f: f.write("\nunix_socket_directories = ''\n")
    pg("pg_ctl","-D",d/"pg","-l",d/"postgres.log","-o","-h 127.0.0.1 -p 56437","-w","start")
    try:
        name="pilot_rehearsal_test"; pg("createdb","-h","127.0.0.1","-p","56437","-U","rehearsal",name)
        e=cut.target_engine("postgresql://rehearsal@127.0.0.1:56437/"+name,"127.0.0.1",name)
        try:
            cut.migrate_empty_target(e);cut.import_bundle(e,bundle)
            snapshot=art.backup_module().Postgres(bins).capture(e,d/"db.dump")
        finally: e.dispose()
    finally: pg("pg_ctl","-D",d/"pg","-m","fast","stop")
    proof,=snapshot["proofs"]
    image=photos/proof["storage_key"]
    if proof["order_id"]!=82 or sha(image.read_bytes())!=proof["sha256"]: raise ValueError("invalid fixture")
    (d/"manifest.json").write_bytes(json.dumps(snapshot,default=str,sort_keys=True).encode())
    with tarfile.open(d/"bundle.tar","w") as t:
        for path,name in [(d/"db.dump","db.dump"),(image,"proof.png"),(d/"manifest.json","manifest.json")]: t.add(path,arcname=name,recursive=False)
    art.backup_module().Age(age).encrypt(d/"bundle.tar",d/"bundle.age",os.environ["DRILL_PUBLIC_RECIPIENT"])
    stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex
    key=P+"archives/"+stamp+".age";data=(d/"bundle.age").read_bytes();version=put(c,key,data)
    marker={"kind":"isolated-fixture-v1","key":key,"version":version,"sha256":sha(data),"photo_sha256":proof["sha256"],"order_id":82}
    put(c,P+"status/"+stamp+".json",json.dumps(marker,sort_keys=True).encode())
    return marker
def monitor(c,now=None):
    now=now or datetime.now(timezone.utc);latest=None
    for page in c.get_paginator("list_objects_v2").paginate(Bucket=B,ExpectedBucketOwner=OWNER,Prefix=P+"status/"):
        for x in page.get("Contents",[]):
            if latest is None or x["LastModified"]>latest["LastModified"]: latest=x
    if latest is None or not 0<=(now-latest["LastModified"]).total_seconds()<=26*3600: raise ValueError("missing or stale checkpoint")
    body=c.get_object(Bucket=B,ExpectedBucketOwner=OWNER,Key=latest["Key"])["Body"]
    try: m=json.loads(body.read(4097))
    finally: body.close()
    stamp=latest["Key"][len(P+"status/"):-5]
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}",stamp) or m.get("kind")!="isolated-fixture-v1" or m.get("key")!=P+"archives/"+stamp+".age" or m.get("order_id")!=82 or not m.get("version") or m["version"]=="null" or not re.fullmatch("[0-9a-f]{64}",m.get("sha256","")): raise ValueError("bad status marker")
    return {"fresh":True,"key":latest["Key"]}
if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("role",choices=("writer","monitor"));a=parser.parse_args()
    if not os.environ.get("DRILL_RELEASE_SHA") or os.environ["DRILL_RELEASE_SHA"]!=os.environ.get("RENDER_GIT_COMMIT"): sys.exit("unapproved release")
    # Cron command overrides may bypass the image's runtime_entry.py.
    # Remove only the upstream image metadata it strips; reject connection overrides.
    for k in ("PG_MAJOR","PG_VERSION","PGDATA"): os.environ.pop(k,None)
    if any(k.startswith("PG") for k in os.environ): sys.exit("unexpected database client override")
    if any(os.getenv(k) for k in ("DATABASE_URL","CL_DATABASE_URL","CL_OBJECT_STORAGE_BACKEND")):sys.exit("unexpected application configuration")
    os.environ.update(CL_APP_ENV="test",CL_DATABASE_URL="sqlite:///:memory:")
    c=boto3.client("s3",region_name="us-west-2",endpoint_url="https://s3.us-west-2.amazonaws.com",aws_access_key_id=os.environ["DRILL_ACCESS_KEY"],aws_secret_access_key=os.environ["DRILL_SECRET_KEY"])
    with tempfile.TemporaryDirectory() as work:
        try: print(json.dumps(writer(c,Path(work)) if a.role=="writer" else monitor(c)))
        except cut.CutoverError as exc: sys.exit("isolated database safeguard: "+str(exc))
        except Exception as exc: sys.exit("isolated "+a.role+" failed: "+type(exc).__name__+" "+("missing or stale" if str(exc)=="missing or stale checkpoint" else "check execution"))
