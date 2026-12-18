import argparse, importlib.util
from pathlib import Path
from .controller import Controller
p=argparse.ArgumentParser(); p.add_argument('--workspace',required=True);p.add_argument('--contract',required=True);p.add_argument('--adapter',required=True,help='trusted local Python adapter, explicitly approved'); a=p.parse_args()
spec=importlib.util.spec_from_file_location('host_adapter',Path(a.adapter)); m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
result=Controller(a.workspace,a.contract,m.create_adapter()).run();print(result);raise SystemExit(0 if result=='PASS' else 2)
