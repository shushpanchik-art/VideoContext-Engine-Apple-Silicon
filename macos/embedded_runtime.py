"""Entry for the signed self-contained runtime. The engine is adjacent, never looked up via cwd."""
import sys
if not (sys.flags.no_site and sys.flags.isolated and sys.flags.dont_write_bytecode):
    raise SystemExit("Require -I -S -B")
from pathlib import Path
import os,runpy
resources=Path(__file__).resolve(strict=True).parent
runtime=resources/'runtime'
engine=resources/'Engine'
site=runtime/'lib/python3.11/site-packages'
main=engine/'VideoContextEngine_v3.19.py'
if Path(sys.executable)!=runtime/'bin/python3.11' or Path(sys.prefix)!=runtime:
    raise SystemExit('unexpected interpreter')
if any(not Path(p).resolve().is_relative_to(runtime) for p in sys.path):
    raise SystemExit('unexpected search path')
if any(p.resolve(strict=True)!=p for p in (engine,site,main)):
    raise SystemExit('unsafe inputs')
sys.path.extend([str(engine),str(site)])
os.environ['SSL_CERT_FILE']=str(site/'certifi/cacert.pem')
os.environ['REQUESTS_CA_BUNDLE']=os.environ['SSL_CERT_FILE']
os.environ["VCE_EMBEDDED_LOCAL"] = "1"
sys.argv=[str(main)]
runpy.run_path(str(main),run_name='__main__')
