#!/usr/bin/env python3
"""Browser smoke test for generated offline HTML (local file only)."""
import argparse
from pathlib import Path
from playwright.sync_api import sync_playwright
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from functools import partial
from threading import Thread

def run(filename:Path,screenshots:Path|None=None):
    errs=[];results=[]
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(SimpleHTTPRequestHandler, directory=str(filename.resolve().parent)))
    Thread(target=server.serve_forever, daemon=True).start()
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True,executable_path='/usr/bin/chromium',args=['--no-sandbox','--disable-gpu'])
        page=browser.new_page(viewport={'width':1550,'height':970}, device_scale_factor=1)
        page.on('pageerror',lambda e: errs.append(str(e)))
        page.set_content(filename.read_text(encoding='utf-8'), wait_until='load')
        page.wait_for_selector('#graph svg',timeout=20000)
        def snapshot(name):
            if screenshots:screenshots.mkdir(parents=True,exist_ok=True);page.screenshot(path=str(screenshots / (name+'.png')),full_page=True)
        def check(name):
            count=page.locator('g.node').count()
            if count==0:raise AssertionError(name+' has no C4/svg nodes')
            results.append((name,count));snapshot(name)
        check('c1')
        # Navigation buttons from breadcrumb instead of invisible node button.
        page.locator('[data-layer="c2"]').first.click();check('c2')
        page.locator('[data-layer="c3"]').first.click();check('c3')
        for mod in ['versions','checks','sources','storage','reporting','parsers','config','cli']:
            page.locator(f'[data-module="{mod}"]').first.click();check('c4_'+mod)
        page.locator('[data-page="flow"]').first.click();check('flow_raw')
        for flow in ['formal','plugin']:
            page.locator(f'[data-flow="{flow}"]').first.click();check('flow_'+flow)
        page.locator('[data-page="data"]').first.click();check('lineage')
        page.locator('[data-data="tree"]').first.click()
        assert page.locator('#tree').is_visible(), 'tree not visible'
        page.locator('[data-data="contracts"]').first.click()
        assert page.locator('.contracts tbody tr').count()==7
        page.locator('[data-page="domain"]').first.click();check('domain')
        # click a node and inspect right panel
        page.locator('g.node').first.click()
        assert page.locator('.inspect-title').count()==1
        # SVG export (support check only, no dialog)
        page.locator('#svgsave').click()
        # screen width adaptation + focus
        page.locator('#focus').click();assert 'focus' in page.locator('body').get_attribute('class')
        browser.close()
    server.shutdown()
    if errs:raise AssertionError('JS errors: '+repr(errs))
    print('PASS',len(results),'views; 7 contracts; tree; inspector; SVG export; focus; no JS errors')
    print(' '.join(f'{n}:{c}' for n,c in results))

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('file',type=Path);parser.add_argument('--screenshots',type=Path);a=parser.parse_args();run(a.file,a.screenshots)
