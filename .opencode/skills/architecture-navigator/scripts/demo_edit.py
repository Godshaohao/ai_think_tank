#!/usr/bin/env python3
"""Demonstrate editing one stable node ID then rebuilding all affected views."""
from __future__ import annotations
import json
from pathlib import Path
from architecture import load, update_element, make_db, build

ROOT=Path(__file__).parents[1]
base=load(ROOT/'examples'/'ai_lib_architecture.json')
edited=update_element(base,'versions','name','versions/ · 有效版本引擎（修改演示）')
edited['page_content']['scenario_question']='演示：新增 LEF 后，如何证明 Rev 成员、检查结果和正式 NL 链接没有混淆？'
before=make_db(base)['diagrams']
after=make_db(edited)['diagrams']
changed=[k for k in base['views'] if before[k]!=after[k]]
output=ROOT/'examples'/'ai_lib_after_edit.html'
source=ROOT/'examples'/'ai_lib_after_edit.json'
source.write_text(json.dumps(edited,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
res=build(edited,output)
log={'edit':['elements.versions.name','page_content.scenario_question'],'changed_svg_views':changed,
     'unchanged_svg_views':[k for k in base['views'] if k not in changed],
     'html_sha256':res['html_sha256'], 'note':'Changing page copy changes the HTML but not unrelated SVG diagrams.'}
(ROOT/'examples'/'edit_demo_result.json').write_text(json.dumps(log,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print(json.dumps(log,ensure_ascii=False,indent=2))
