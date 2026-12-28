import json
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from test_entries import local_site
from backend.aup_directory import projection
from backend.directory_evidence import review

def test_export(local_site):
    data = projection(dict(acceleratorKeys=['delta','echo','outside'],resources=[
        dict(key=str(i),metadata=dict(acceleratorKeys=[key]),
             requirements={'cpu':str(i+1),'memory':'8Gi','amd.com/gpu':'1'})
        for i,key in enumerate(['delta','echo'])]),
        dict(enabled=True, minimum_to_start=5, rates={'delta':0,'outside':7}))
    data.update(preview_ttl_seconds=300,source='aup_directory',run_id='a'*32,input_sha256='b'*64,
                observed_at='2026-01-01T00:00:00Z',private='omit-this',readiness=review(data))
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        page=browser.new_page()
        page.set_default_timeout(5000)
        events=[]
        def serve(route):
            url=route.request.url
            if url==local_site+'/api/cloud-accounts':
                return route.fulfill(json=dict(profiles=dict(test=dict(name='test',platform='aup',alias='omit-this')),
                                               platforms={'aup':{}},revision='test',legacy=[]))
            if url==local_site+'/api/cloud-accounts/read-directory':
                events.append(url)
                return route.fulfill(json=data)
            if url==local_site+'/api/cloud-accounts/directory-preview':
                return route.fulfill(json=dict(can_apply=False,run_id=data['run_id'],input_sha256=data['input_sha256']))
            if not url.startswith(local_site+'/') or route.request.method!='GET':
                events.append(url)
                return route.abort()
            route.continue_()
        page.route('**/*',serve)
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "accounts")
        section=page.locator('section.directory')
        section.locator('select').first.select_option('test')
        section.get_by_text('授权本次只读查询').click()
        for i,key in enumerate(['delta','echo']):
            section.locator('.quote select').first.select_option(str(i))
            with page.expect_download() as download:
                section.get_by_text(f'导出第 {i+1} 行目录快照').click()
            raw=download.value.path().read_text('utf8')
            assert 'outside' not in raw and 'omit-this' not in raw
            doc=json.loads(raw)
            assert doc['candidates']==[{'key':key,'rate':None if i else '0'}]
            assert doc['requirements']['cpu']==i+1 and doc['row']==i+1
            assert doc['actual_hardware'] is None and doc['charged'] is None and not doc['can_apply']
        section.get_by_text('清除快照').click()
        expect(section.get_by_text('导出第',exact=False)).to_have_count(0)
        assert events==[local_site+'/api/cloud-accounts/read-directory']
        browser.close()
