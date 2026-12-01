"""Black-box checks against a private, temporary site at the production project path."""
import functools
import hashlib
import http.server
import json
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
ENGINE = sys.argv[1]
SCOPE = '/examen-civique-cr/'
KEY = 'civicCROfficialFirst2026'
PAYLOAD_SHA = 'eca8a45eadade36eadec143a1c626d1eeaddb6a82f5df5a4839253d0ff1c1678'
RELEASE = re.search(r"^const RELEASE = '([^']+)';", (ROOT/'sw.js').read_text(), re.M)[1]
QUOTAS = {'V.symboles':3,'V.laicite':2,'V.situation':6,'I.democratie':3,'I.organisation':2,'I.europe':1,
          'D.droits':2,'D.devoirs':3,'D.situation':6,'H.histoire':3,'H.geographie':3,'H.patrimoine':2,
          'S.residence':1,'S.sante':1,'S.travail':1,'S.education':1}
VIEWS = ['dashboard', 'lessons', 'bank', 'practice', 'revision', 'sources', 'saveview']
SUCCESS = []
errors = []


def good(name):
    SUCCESS.append(name)
    print('PASS', name, flush=True)


class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def log_message(self, *args):
        pass


@contextmanager
def site(temp):
    folder = temp / 'public' / SCOPE.strip('/')
    folder.mkdir(parents=True)
    for path in ROOT.iterdir():
        if path.name.startswith('.'): continue
        if path.is_file(): shutil.copy(path, folder / path.name)
    (folder.parent/'qa-observer.html').write_text('<!doctype html><title>Service worker lifecycle observer</title>')
    def start(port):
        handler = functools.partial(Handler, directory=folder.parent)
        server = http.server.ThreadingHTTPServer(('127.0.0.1', port), handler)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        return server

    server = start(0)
    port = server.server_port

    @contextmanager
    def disconnect(ctx):
        # A stopped origin works across engines, including WebKit where the
        # browser automation's offline flag can abort navigations before the worker.
        nonlocal server
        server.shutdown()
        server.server_close()
        try:
            with socket.socket() as probe:
                assert probe.connect_ex(('127.0.0.1', port)) != 0, 'Origin still reachable'
            if ENGINE == 'chromium': ctx.set_offline(True)
            yield
        finally:
            server = start(port)
            if ENGINE == 'chromium': ctx.set_offline(False)

    try: yield folder, f'http://127.0.0.1:{port}{SCOPE}', disconnect
    finally: server.shutdown(); server.server_close()


def setup(pg, url):
    pg.set_default_timeout(8000)
    pg.emulate_media(reduced_motion='reduce')
    pg.on('pageerror', lambda error: errors.append(str(error)))
    pg.on('dialog', lambda d: d.accept())
    pg.goto(url, wait_until='load')
    ready(pg)


def ready(pg):
    pg.locator('main:not([inert])').wait_for()


def poll(pg, expression, timeout=10000):
    # Playwright's wait_for_function uses string evaluation, which WebKit correctly
    # rejects under the production CSP. Poll through the debugging protocol instead.
    deadline = time.monotonic() + timeout / 1000
    while time.monotonic() < deadline:
        if pg.evaluate(expression): return
        time.sleep(0.10)
    raise AssertionError('Timed out observing ' + expression)


def warm(pg):
    poll(pg, "navigator.serviceWorker.controller && document.querySelector('[data-offline-status]').textContent.includes('Prêt hors connexion')",
                         timeout=15000)


def nav(pg, view):
    pg.locator(f'[data-nav="{view}"]').click()
    assert pg.locator('.view.active').get_attribute('id') == view


def btn(pg, selector):
    pg.locator(selector).click()


def state(pg):
    return pg.evaluate('JSON.parse(backupCode()).progress')


def active(pg):
    return state(pg)['active']


def no_overflow(pg, desc):
    sizes = pg.evaluate('({client: document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth})')
    assert sizes['scroll'] <= sizes['client'] + 1, (desc, sizes)


def discard(pg):
    nav(pg,'practice')
    btn(pg,'#resumePractice button[onclick="discardDraft()"]')


def content_checks(pg, content):
    questions = content['questions']
    assert len(set(q['id'] for q in questions)) == len(questions) == 241
    assert Counter(q['kind'] for q in questions) == {'K':209, 'M':32}
    assert all(len(q['o']) == 4 and 0 <= q['a'] < 4 for q in questions)
    assert len(content['dailyLessons']) == 12
    assert all(l['sections'] and l['focus'] and l['themes'] for l in content['dailyLessons'])
    assert len(content['referenceFiches']) == 16
    raw = pg.locator('#payload').text_content()
    assert hashlib.sha256(raw.encode()).hexdigest() == PAYLOAD_SHA
    good('Release payload, 209 knowledge questions, 32 scenarios, 12 lessons, 16 syllabus references')

    # Test render, selection, result and source rendering for every question.
    # Seed through the same quiz entry point the bank buttons call. All interactions below use the DOM.
    evidence = pg.evaluate("""() => {
      const refs = new Set(); let tested=0;
      for (const q of C.questions) {
        startQuiz([q], 'Test', false, false);
        const box=document.querySelector('#quizbox');
        const choices=Array.from(box.querySelectorAll('.opt'));
        if(choices.length!==4 || !choices.every(b=>b.getBoundingClientRect().width>0 &&
          getComputedStyle(b.querySelector('.answer')).visibility==='visible' && b.textContent.trim()) ||
          box.querySelector('.feedback') || box.querySelector('.question').textContent!==q.p) throw Error(q.id+' initial');
        const source=box.querySelector('.sourcebox');
        if(!source?.textContent.trim() || !source.querySelector('a[href^="https:"]')) throw Error(q.id+' source');
        if(!(source.compareDocumentPosition(choices[0]) & Node.DOCUMENT_POSITION_FOLLOWING) || !source.querySelector('a')) throw Error(q.id+' order');
        const right=choices.findIndex(b=>b.querySelector('.answer').textContent===q.o[q.a]);
        if(right<0) throw Error(q.id+' answer');
        choices[(right+1)%4].click();
        if(!box.querySelector('.feedback.bad')) throw Error(q.id+' wrong');
        box.querySelectorAll('.opt')[right].click();
        if(box.querySelector('.feedback.bad') || !box.querySelector('.feedback')?.textContent.includes(q.o[q.a])) throw Error(q.id+' right');
        if(q.kind==='K' && !source.querySelector('a').href.endsWith(q.sourceFragment)) throw Error(q.id+' official stem');
        const ref=q.correctionSource;
        const evidence=box.querySelector('.evidence');
        if(!evidence || (ref
          ? evidence.querySelector('a')?.getAttribute('href')!==ref.url || !evidence.textContent.includes(ref.note || ref.label)
          : q.id!=='K164' || !evidence.textContent.includes('à confirmer'))) throw Error(q.id+' evidence');
        for(const a of box.querySelectorAll('.sourcebox a,.evidence a')) {
          if(new URL(a.href).protocol!=='https:') throw Error(q.id+' URL'); refs.add(a.href);
        }
        box.querySelector('.qfooter .primary').click();
        const bill=document.querySelector('#resultbox');
        if(bill.querySelector('h1').textContent!=='1/1' || !bill.querySelector('.review .sourcebox a') ||
            bill.querySelector('.review .evidence').innerHTML!==evidence.innerHTML) throw Error(q.id+' review');
        tested++;
      }
      return {tested, anchoredDestinations:refs.size};
    }""")
    assert evidence['tested']==241
    good(f"All 241 question screens, 964 answer choices, wrong/right scoring, source attribution, explanations and corrected-answer links ({evidence['anchoredDestinations']} referenced destinations)")


def routes(pg, data):
    for view in VIEWS:
        nav(pg,view)
        no_overflow(pg,view)
    nav(pg,'dashboard')
    btn(pg,'#dashboard .hero button:first-child')
    assert pg.locator('#lesson-day-0').evaluate('e=>e===document.activeElement')
    for i, lesson in enumerate(data['dailyLessons']):
        nav(pg,'dashboard')
        btn(pg,f'.daybody button[onclick="openLesson({i})"]')
        node = pg.locator(f'#lesson-day-{i}')
        assert node.locator('h2').text_content()==lesson['title']
        assert node.locator('.lesson-unit').count()==len(lesson['sections'])
        node.locator('.lesson-sources summary').click()
        assert node.locator('.lesson-sources a:visible').count()>0
        if i<11:
            node.get_by_role('button',name='Jour suivant').click()
            assert pg.locator(f'#lesson-day-{i+1}').evaluate('e=>e===document.activeElement')
        nav(pg,'lessons')
        node.locator('.actions button').first.click()
        if i<10: assert active(pg)['label'].startswith('Jour '+str(i+1))
        elif i==10: assert active(pg)['full']
        else: assert active(pg)['recall']
        discard(pg)
    nav(pg,'dashboard')
    btn(pg,'#dashboard .hero button:nth-child(2)')
    assert len(active(pg)['items'])==40
    discard(pg)
    nav(pg,'dashboard')
    btn(pg,'#dashboard .hero button:nth-child(3)')
    ids=[]
    for page in range(14):
        rows=pg.locator('#bankList .bankrow strong').all_text_contents()
        assert len(rows)==(14 if page==13 else 15)
        ids.extend(rows)
        if page<13: btn(pg,'#bankPages button:last-child')
    assert ids==[q['p'] for q in data['questions'] if q['kind']=='K']
    assert pg.locator('#bankPages button:last-child').is_disabled()
    btn(pg,'#bankPages button:first-child')
    for theme in 'VIDHS':
        pg.select_option('#bankTheme', theme)
        assert pg.locator('#bankCount').text_content().startswith(str(sum(q['kind']=='K' and q['t']==theme for q in data['questions']))+' questions')
    pg.select_option('#bankTheme','')
    pg.fill('#bankSearch','xxxx00000')
    assert 'Aucune question' in pg.locator('#bankList').text_content()
    pg.fill('#bankSearch',ids[0])
    btn(pg,'#bankList .bankrow button')
    assert pg.locator('#quizbox .question').text_content()==ids[0]
    discard(pg)
    nav(pg,'sources')
    assert pg.locator('#sourceslist .resource a[href^="https:"]').count()==6
    nav(pg,'dashboard')
    btn(pg,'#dashboard .savepanel button')
    assert pg.locator('.view.active').get_attribute('id')=='saveview'
    nav(pg,'practice')
    btn(pg,'#modes button[onclick="showReviewList(false)"]')
    assert not state(pg)['missed']
    for fn,count,extra in [('beginOfficial',12,None),('beginRecall',12,'recall'),('beginScenarios',16,'scenario')]:
        nav(pg,'practice')
        btn(pg,f'#modes button[onclick="{fn}()"]')
        draft=active(pg)
        assert len(draft['items'])==count
        if extra=='recall':
            assert pg.locator('#quizbox .opt').count()==0
            btn(pg,'#quizbox .freecover button')
            assert pg.locator('#quizbox .opt').count()==4 and active(pg)['revealed']=={'0':True}
        if extra=='scenario': assert all(x['id'].startswith('M') for x in draft['items'])
        discard(pg)
    good('All seven sections, all 12 lesson shortcuts, next-day and practice routes, three dashboard shortcuts, all 14 bank pages, five filters, search, all training modes')


def distributions(pg):
    observed=pg.evaluate("""() => {
        const original=startQuiz; const counts=[]; const orders=new Set();
        try {
          startQuiz=(items,label,full)=>{if(!full || new Set(items.map(q=>q.id)).size!==40) throw Error('quota');
            const bySub={}; for(const q of items) {
              if (!C.questions.includes(q) || q.usage === 'revision_complementaire') throw Error('Supplement in mock exam');
              bySub[q.sub]=(bySub[q.sub]||0)+1;
            }
            counts.push(bySub); orders.add(items.map(q=>q.id).join('|'));};
          for(let i=0;i<1000;i++) startMock();
        } finally {startQuiz=original;}
        return {counts, orders:orders.size};
    }""")
    assert observed['orders']==1000 and all(row==QUOTAS for row in observed['counts'])
    good('1,000 independently checked mock draws with 40 unique IDs, 28 knowledge / 12 scenarios, every one of 16 prescribed quotas, 1,000 distinct orders')


def timing_and_scores(pg, qmap):
    for score,passed in [(31,False),(32,True)]:
        nav(pg,'practice')
        btn(pg,'#modes button[onclick="startMock()"]')
        draft=active(pg)
        chosen={}
        assert pg.locator('#clock').inner_text().startswith(('45:','44:'))
        for i,item in enumerate(draft['items']):
            right=item['order'].index(qmap[item['id']]['a'])
            if i<score or i==score:
                pick=right if i<score else (right+1)%4
                chosen[item['id']]=item['order'][pick]
                pg.locator('#quizbox button.opt').nth(pick).evaluate('e=>e.click()')
            assert pg.locator('#quizbox .feedback').count()==0
            pg.locator('#quizbox .qfooter .primary').evaluate('e=>e.click()')
        assert pg.locator('#resultbox h1').inner_text()==f'{score}/40'
        assert ('atteint' in pg.locator('#resultbox h3').inner_text()) == passed
        assert pg.locator('#resultbox .review').count()==40
        assert pg.locator('#resultbox .review[open]').count()==40-score
        result=state(pg)['history'][0]
        assert all(row['choice']==chosen.get(row['id']) for row in result['review'])
        if score==31:
            btn(pg,'#resultbox button[onclick="startMock()"]')
            assert len(active(pg)['items'])==40
            discard(pg)
    nav(pg,'practice')
    btn(pg,'#modes button[onclick="showReviewList(false)"]')
    btn(pg,'#reviewCollection button[onclick="reviewMissed()"]')
    assert active(pg)['label']=='Mes erreurs'
    discard(pg)
    nav(pg,'lessons')
    btn(pg,'#lesson-day-11 .actions button')
    assert active(pg)['label']=='Mes erreurs'
    discard(pg)
    nav(pg,'practice')
    pg.locator('#history button').first.click()
    assert pg.locator('#resultbox h1').inner_text()=='32/40'
    assert pg.locator('#resultbox details').count()==40
    btn(pg,'#resultbox .actions button:last-child')
    assert pg.locator('#modehome').is_visible()
    good('Scoring threshold 31/40 and 32/40, incorrect/unanswered worth zero, delayed mock correction, 40 reviews, repeat mock, mistake revision and historical corrections')


def persistence(browser_type, temp, folder, url, disconnect):
    profile = temp/'profile'
    opts = {'viewport':{'width':390,'height':844},'is_mobile':True,'has_touch':True}
    def launch(): return browser_type.launch_persistent_context(str(profile), **opts)
    ctx=launch()
    pg=ctx.new_page()
    setup(pg,url);warm(pg)
    nav(pg,'lessons')
    pg.locator('#lesson-day-3 input').check()
    nav(pg,'bank')
    pg.locator('#bankList button').first.click()
    pg.locator('#quizbox .opt').first.click()
    pg.locator('#quizbox .qfooter .primary').click()
    nav(pg,'practice')
    btn(pg,'#modes button[onclick="startMock()"]')
    pg.locator('#quizbox .opt').nth(2).click()
    btn(pg,'#quizbox .qfooter .primary')
    pg.locator('#quizbox .opt').first.click()
    btn(pg,'#quizbox .qfooter .primary')
    before=state(pg)
    assert len(before['active']['answers'])==2
    assert before['done']==[3] and len(before['history'])==1
    assert before['history'][0]['review']
    nav(pg,'dashboard')
    assert pg.locator('#resumeDashboard button').first.is_visible()
    btn(pg,'#resumeDashboard button:first-child')
    nav(pg,'saveview')
    assert pg.locator('#resumeSave button').first.is_visible()
    btn(pg,'#resumeSave button:first-child')
    nav(pg,'practice')
    btn(pg,'#resumePractice button:first-child')
    ctx.close()
    ctx=launch()
    pg=ctx.new_page()
    setup(pg,url)
    assert active(pg)==before['active'] and state(pg)==before
    assert pg.locator('#quizbox .question').is_visible()
    btn(pg,'#quizbox .qfooter .secondary')
    assert pg.locator('#quizbox .opt.sel').inner_text().startswith('A')
    btn(pg,'#quizbox .qfooter .primary')
    assert active(pg)==before['active']
    warm(pg)
    good('Full persistent browser close/relaunch, identical quiz order, answers, position, start time, lesson and history')
    with disconnect(ctx):
        pg.reload(wait_until='load')
        ready(pg)
        assert state(pg)==before
        assert pg.locator('#quizbox .question').is_visible()
        pg.locator('#quizbox .opt').nth(1).click()
        offline_answer=state(pg)
        assert len(offline_answer['active']['answers'])==3
        p2=ctx.new_page()
        setup(p2,url+'?offline-launch');assert state(p2)==offline_answer
        nav(p2,'lessons'); assert p2.locator('#lesson-day-3 input').is_checked()
        nav(p2,'bank'); assert p2.locator('.bankrow').count()==15
        nav(p2,'sources');assert p2.locator('#sourceslist a').count()==6
        p2.close()
    good('Stopped HTTP origin: offline reload, cold-tab launch, lesson, bank, sources and answer saving')
    # Update a separate temporary copy of the published shell under exactly the same origin.
    sw=folder/'sw.js'
    original=sw.read_text()
    html=folder/'index.html'
    html0=html.read_text()
    html.write_text(html0.replace('<title>','<meta name="qa-release" content="next"><title>',1))
    sw.write_text(original.replace("const RELEASE = '","const RELEASE = 'qa-update-",1))
    pg.evaluate("async()=>{const r=await navigator.serviceWorker.ready; await r.update();}")
    poll(pg, "()=>navigator.serviceWorker.getRegistration().then(r=>Boolean(r.waiting))",timeout=25000)
    assert pg.locator('meta[name=qa-release]').count()==0 and state(pg)==offline_answer
    # An out-of-scope same-origin tab can observe activation without keeping an
    # old controlled client open. Cache creation alone only proves installation.
    observer=ctx.new_page()
    observer.goto(url+'../qa-observer.html')
    for window in ctx.pages:
        if window != observer: window.close()
    poll(observer, """async () => {
      const r=await navigator.serviceWorker.getRegistration('/examen-civique-cr/');
      const names=(await caches.keys()).filter(n=>n.startsWith('examen-civique-cr:'));
      return r?.active?.state==='activated' && !r.waiting && !r.installing &&
        names.length===1 && names[0].includes('qa-update-');
    }""",timeout=25000)
    ctx.close()
    ctx=launch(); pg=ctx.new_page()
    setup(pg,url)
    assert pg.locator('meta[name=qa-release]').count()==1, 'Restart did not receive updated HTML'
    assert state(pg)==offline_answer, 'Saved exam differs after update'
    warm(pg)
    with disconnect(ctx):
        pg.reload(wait_until='load');ready(pg)
        assert pg.locator('meta[name=qa-release]').count()==1 and state(pg)==offline_answer
    good('Real service-worker update staged while an exam was open, new shell activated after close, identical progress and correct offline release')
    nav(pg,'saveview')
    with pg.expect_download() as dl:
        btn(pg,'#saveview button[onclick="exportProgress()"]')
    disk=temp/'backup.json'
    dl.value.save_as(disk)
    code=pg.locator('#backupText').input_value()
    backup=json.loads(code)
    assert json.loads(disk.read_text())==backup and backup['progress']==offline_answer
    btn(pg,'#saveview button[onclick="copyProgress()"]')
    assert pg.locator('#backupText').input_value()
    pg.locator('#importText').fill('{"format":"other"}')
    btn(pg,'#saveview button[onclick^="restoreText"]')
    assert 'Impossible' in pg.locator('#backupMessage').inner_text() and state(pg)==offline_answer
    legacy={'format':'civic-cr-progress','version':1,'progress':{'done':[1,2],'history':[{'date':'01/01/2020','label':'Ancien entraînement','full':False,'score':1,'total':2}],'missed':['K001']}}
    pg.locator('#importText').fill(json.dumps(legacy))
    btn(pg,'#saveview button[onclick^="restoreText"]')
    assert state(pg)=={**legacy['progress'], 'bookmarks': []}
    pg.locator('#backupFile').set_input_files(str(disk))
    poll(pg, "document.querySelector('#resumeSave button') !== null")
    assert state(pg)==offline_answer
    btn(pg,'#resumeSave button:first-child')
    assert active(pg)==offline_answer['active']
    # An old start timestamp should expire the mock and create one result only.
    expired=json.loads(code)
    expired['progress']['active']['started']-=46*60*1000
    nav(pg,'saveview');pg.fill('#importText',json.dumps(expired))
    btn(pg,'#saveview button[onclick^="restoreText"]')
    btn(pg,'#resumeSave button:first-child')
    assert pg.locator('#resultbox h1').is_visible() and 'active' not in state(pg)
    assert len(state(pg)['history'])==len(offline_answer['history'])+1
    final_progress=state(pg)
    good('JSON download and file restore, visible copyable backup, v3 text import, rejected malformed backup, resumed timer expires and records exactly one result')

    # Exercise the archive independently of Cache Storage, then close the
    # whole browser before its very first request with the origin stopped.
    await_cache_deletion = """async () => {
      for (const name of await caches.keys()) {
        if (name.startsWith('examen-civique-cr:')) await caches.delete(name);
      }
    }"""
    pg.evaluate(await_cache_deletion)
    with disconnect(ctx):
        pg.reload();ready(pg);warm(pg)
        assert state(pg)==final_progress
    good('Offline shell and progress recovered from the separate archive after losing Cache Storage')
    ctx.close()
    ctx=launch()
    with disconnect(ctx):
        pg=ctx.new_page()
        setup(pg,url);warm(pg)
        assert state(pg)==final_progress
        nav(pg,'bank');assert pg.locator('.bankrow').count()==15
    ctx.close()
    sw.write_text(original); html.write_text(html0)
    good('First launch after full browser shutdown with origin already stopped, updated shell and identical saved progress')


def fallback_checks(browser, url):
    for mode, script, label in [
        ('mirror', "Object.defineProperty(window,'indexedDB',{get(){throw new Error('disabled')}});", 'stockage de secours'),
        ('primary', "Object.defineProperty(window,'localStorage',{get(){throw new Error('disabled')}});", 'IndexedDB'),
        ('manual', "for(const k of ['indexedDB','localStorage']) Object.defineProperty(window,k,{get(){throw new Error('disabled')}});", 'Stockage indisponible')
    ]:
        ctx=browser.new_context()
        ctx.add_init_script(script)
        pg=ctx.new_page();setup(pg,url)
        pg.locator('#homeSaveStatus').filter(has_text=label).wait_for()
        pg.locator('#daylist input').nth(4).check()
        nav(pg,'practice');btn(pg,'#modes button[onclick="beginRecall()"]')
        btn(pg,'#quizbox .freecover button')
        pg.locator('#quizbox .opt').nth(1).click()
        expected=state(pg)
        if mode!='manual':
            pg.reload();ready(pg)
            actual=state(pg)
            assert actual==expected, (mode, {k:(expected.get(k),actual.get(k)) for k in expected.keys()|actual.keys() if expected.get(k)!=actual.get(k)})
        else:
            nav(pg,'saveview')
            with pg.expect_download() as dl: btn(pg,'#saveview button[onclick="exportProgress()"]')
            assert dl.value.suggested_filename.endswith('.json')
            assert json.loads(pg.locator('#backupText').input_value())['progress']==expected
        ctx.close()
    legacy_ctx=browser.new_context()
    legacy_ctx.add_init_script("""if(!sessionStorage.getItem('seed')){
      localStorage.setItem('civicCROfficialFirst2026', JSON.stringify({done:[3,9],history:[],missed:['K001']}));
      sessionStorage.setItem('seed','1');
    }""")
    pg=legacy_ctx.new_page();setup(pg,url)
    pg.locator('#homeSaveStatus').filter(has_text='IndexedDB').wait_for()
    assert state(pg)['done']==[3,9] and state(pg)['missed']==['K001']
    pg.evaluate("localStorage.removeItem('civicCROfficialFirst2026')")
    pg.reload();ready(pg)
    assert state(pg)['done']==[3,9] and state(pg)['missed']==['K001']
    legacy_ctx.close()
    good('IndexedDB-only and localStorage-only reload, both blocked with working manual export, and existing v3 localStorage migrated to IndexedDB')


def layout(browser,url):
    for width,height in [(320,568),(375,667),(390,844),(430,932),(844,390),(1280,800)]:
        mobile=width!=1280
        ctx=browser.new_context(viewport={'width':width,'height':height},is_mobile=mobile,has_touch=mobile)
        pg=ctx.new_page();setup(pg,url)
        for view in VIEWS:
            nav(pg,view);no_overflow(pg,f'{view} at {width}')
        nav(pg,'practice');btn(pg,'#modes button[onclick="beginOfficial()"]')
        pg.locator('#quizbox .opt').first.click()
        no_overflow(pg,'question at '+str(width))
        answers=pg.locator('#quizbox .opt .answer')
        assert all(a.is_visible() for a in answers.all())
        assert pg.locator('#quizbox .feedback .evidence a').first.is_visible()
        # Last tab is reachable even when the tab strip itself scrolls horizontally.
        nav(pg,'saveview')
        ctx.close()
    good('Six viewports (320, 375, 390, 430, 844 landscape, 1280 CSS px) on all navigation sections and corrected questions')


def two_tabs(browser, url):
    ctx=browser.new_context()
    a=ctx.new_page();setup(a,url)
    b=ctx.new_page();setup(b,url)
    a.locator('#daylist input').first.check()
    poll(b, "saved.done.includes(0)")
    b.locator('#daylist input').nth(1).check()
    poll(a, "saved.done.includes(1)")
    b.close()
    a.reload();ready(a)
    assert state(a)['done']==[0,1]
    ctx.close()
    good('Two open tabs observe each other’s edits; closing an idle tab preserves newer progress')


def official_parcours_checks(browser, url):
    ctx = browser.new_context(viewport={'width':375,'height':812}, is_mobile=True, has_touch=True)
    try:
        pg = ctx.new_page()
        setup(pg, url)
        nav(pg, 'practice')
        pg.get_by_role('button', name='Parcourir les 209 questions').click()
        box = pg.locator('#quizbox')
        next_button = box.get_by_role('button', name='Suivante')
        assert next_button.evaluate('(el) => el.getBoundingClientRect().bottom <= innerHeight')
        mark = box.get_by_role('button', name='Marquer pour réviser')
        first_id = active(pg)['items'][0]['id']
        mark.click()
        assert mark.get_attribute('aria-pressed') == 'true'
        assert state(pg)['bookmarks'] == [first_id]
        assert pg.evaluate("wrongIdsForReview()") == []
        mark.click()
        assert state(pg)['bookmarks'] == []
        mark.click()
        box.locator('.opt').nth(pg.evaluate('quiz.items[0].options.findIndex(o => o.correct)')).click()
        assert next_button.evaluate('(el) => el.getBoundingClientRect().bottom <= innerHeight')
        next_button.click()
        assert box.locator('.opt.sel').count() == 0
        assert box.locator('.feedback').count() == 0
        bounds = box.locator('.question').bounding_box()
        header_bottom = pg.locator('.top').bounding_box()
        assert bounds['y'] >= header_bottom['y'] + header_bottom['height'] - 1
        assert bounds['y'] < pg.viewport_size['height'] - 90
        box.locator('.opt').first.evaluate('''el => {
          el.dispatchEvent(new PointerEvent('pointerdown', {bubbles:true,pointerType:'touch',pointerId:7,clientX:40,clientY:120}));
          el.dispatchEvent(new PointerEvent('pointermove', {bubbles:true,pointerType:'touch',pointerId:7,clientX:40,clientY:190}));
          el.dispatchEvent(new PointerEvent('pointerup', {bubbles:true,pointerType:'touch',pointerId:7,clientX:40,clientY:190}));
          el.dispatchEvent(new MouseEvent('click', {bubbles:true,cancelable:true,detail:1}));
        }''')
        assert len(active(pg)['answers']) == 1
        assert box.locator('.opt.sel').count() == 0
        wrong_id = active(pg)['items'][1]['id']
        box.locator('.opt').nth(pg.evaluate('quiz.items[1].options.findIndex(o => !o.correct)')).click()
        assert box.locator('.feedback').is_visible()
        snapshot = state(pg)['active']
        nav(pg, 'practice')
        btn(pg, '#modes button[onclick="showReviewList(false)"]')
        assert pg.locator('#reviewCollection details').count() == 1
        assert pg.evaluate('wrongIdsForReview()') == [wrong_id]
        assert pg.locator('#reviewCollection button').count() == 0
        btn(pg, '#modes button[onclick="showReviewList(true)"]')
        assert pg.locator('#reviewCollection details').count() == 1
        assert active(pg) == snapshot
        assert snapshot['parcours'] and snapshot['index'] == 1 and len(snapshot['answers']) == 2
        assert len({item['id'] for item in snapshot['items']}) == 209
        assert pg.evaluate("cleanBackup(backupCode()).active.index") == 1
        pg.reload()
        ready(pg)
        assert state(pg)['active'] == snapshot and box.locator('.feedback').is_visible()
        theme = box.locator('#parcoursTheme')
        starts = pg.evaluate("Object.keys(N).map(t => quiz.items.findIndex(q => q.t === t))")
        assert len(starts) == 5
        for start in starts:
            box.locator('.parcours-navigation > summary').click()
            theme.select_option(str(start))
            assert active(pg)['index'] == start
            assert not box.locator('.parcours-navigation').evaluate('el => el.open')
            assert pg.evaluate("document.activeElement.id !== 'parcoursTheme'")
        number = box.get_by_label('Numéro de question')
        box.locator('.parcours-navigation > summary').click()
        number.fill('209')
        number.press('Enter')
        assert active(pg)['index'] == 208 and box.get_by_text('Terminer et corriger').is_visible()
        box.locator('.parcours-navigation > summary').click()
        number.fill('210')
        box.get_by_role('button', name='Aller', exact=True).click()
        assert active(pg)['index'] == 208
        slider = box.get_by_role('slider')
        slider.press('Home')
        assert active(pg)['index'] == 0
        slider.press('ArrowRight')
        assert active(pg) == snapshot and box.locator('.feedback').is_visible()
        number.fill('137')
        number.press('Enter')
        pg.reload()
        ready(pg)
        assert active(pg)['index'] == 136 and active(pg)['answers'] == snapshot['answers']
        box.locator('.parcours-navigation > summary').click()
        assert slider.input_value() == number.input_value() == '137'
        no_overflow(pg, 'parcours navigation')
        number.fill('2')
        number.press('Enter')

        assert pg.evaluate("""() => {
          const box = document.querySelector('#quizbox');
          const seen = [quiz.items[0].id];
          for (let i = 1; i < 209; i++) {
            const question = quiz.items[quiz.index];
            if (quiz.index !== i || question.kind !== 'K' ||
                box.querySelector('.question').textContent !== question.p) return false;
            seen.push(question.id);
            if (i < 208) box.querySelector('.qfooter .primary').click();
          }
          return new Set(seen).size === 209 &&
            new Set(quiz.items.map(q => q.t)).size === 5;
        }""")
        box.get_by_role('button', name='Terminer et corriger').click()
        assert pg.locator('#resultbox .review').count() == 209
        pg.reload()
        ready(pg)
        assert state(pg)['history'][0]['total'] == 209
        assert len(state(pg)['history'][0]['review']) == 209
        assert state(pg)['bookmarks'] == [first_id] and first_id not in state(pg)['missed']
        assert state(pg)['wrong'] == [wrong_id]
        assert pg.evaluate('''() => {
          const wrong = saved.wrong;
          delete saved.wrong;
          const recovered = savedWrongIds();
          saved.wrong = wrong;
          return recovered;
        }''') == [wrong_id]
    finally:
        ctx.close()
    good('Complete official parcours: 209 distinct questions, five themes, feedback, resume and saved results')


def revision_checks(browser, url):
    ctx = browser.new_context(viewport={'width':375,'height':812}, is_mobile=True, has_touch=True)
    pg = ctx.new_page()
    setup(pg, url + '#revision')
    assert pg.locator('.view.active').get_attribute('id') == 'revision'
    pack = json.loads((ROOT/'revision-2026-11-27.json').read_text())
    assert len(pack['questions']) == 35 and len(pack['astuces']) == 8
    assert pg.locator('#revision-index button').count() == 35
    for i, tip in enumerate(pack['astuces']):
        card = pg.locator('#revision-tips details').nth(i)
        card.locator('summary').click()
        assert tip['action'] in card.inner_text() and tip['exemple'] in card.inner_text()
        assert card.locator('button').count() == len(tip['exercicesAssocies'])
        no_overflow(pg, tip['id'])
    pg.get_by_role('button', name='Réviser les 11 nouveaux exercices').click()
    assert len(active(pg)['items']) == 11
    assert pg.locator('#quizbox .opt.sel').count() == 0
    discard(pg)
    nav(pg, 'revision')
    first = pg.locator('#revision-tips button').first
    first_id = first.get_attribute('data-revision-question')
    first.click()
    assert active(pg)['items'][0]['id'] == first_id
    discard(pg)
    nav(pg, 'dashboard')
    pg.get_by_role('button', name='Révision complémentaire', exact=True).click()
    assert pg.url.endswith('#revision')
    for kind, label in [('M', 'Commencer les 21 situations'), ('K', 'Commencer les 14 questions')]:
        pg.get_by_role('button', name=label).click()
        expected = {q['id'] for q in pack['questions'] if q['kind'] == kind}
        assert {row['id'] for row in active(pg)['items']} == expected
        pg.locator('#quizbox .opt').nth(1).click()
        pg.locator('#quizbox .qfooter .primary').click()
        before = state(pg)
        pg.reload(); ready(pg)
        assert state(pg) == before and pg.locator('#quizbox .opt:visible').count() == 4
        nav(pg, 'revision')
        assert pg.locator('#resumeRevision button').first.is_visible()
        discard(pg)
        nav(pg, 'practice')
        pg.get_by_role('button', name='Ouvrir la révision').click()
    pg.evaluate("""() => {
      for (const q of revision.questions) {
        const entry = document.querySelector('#revision-index button[data-revision-question="' + q.id + '"]');
        entry.click();
        const box = document.querySelector('#quizbox');
        if (box.querySelector('.question').textContent !== q.p || box.querySelector('.feedback')) throw Error(q.id);
        const source = box.querySelector('.sourcebox');
        if (!source.querySelector('a') || !source.textContent.includes(q.kind === 'M' ? 'reconstituée' : 'Variante')) throw Error(q.id + ' label');
        for (const ref of q.observationsPubliques) {
          const report = revisionObservations.get(ref.id);
          if (![...source.querySelectorAll('a')].some(a => a.href === revision.sources[report.sourceId].url)) throw Error(q.id + ' origin');
        }
        const right = [...box.querySelectorAll('.opt .answer')].findIndex(a => a.textContent === q.o[q.a]);
        if (right < 0 || box.querySelectorAll('.opt').length !== 4) throw Error(q.id + ' choices');
        box.querySelectorAll('.opt')[(right + 1) % 4].click();
        if (!box.querySelector('.feedback.bad')) throw Error(q.id + ' wrong');
        box.querySelectorAll('.opt')[right].click();
        if (box.querySelector('.feedback.bad') || !box.querySelector('.feedback').textContent.includes(q.ex)) throw Error(q.id + ' scoring');
        const evidence = box.querySelector('.evidence');
        const hrefs = new Set([...evidence.querySelectorAll('a')].map(a => a.href));
        if (!evidence.textContent.includes(q.piege) || !hrefs.has(q.repereProgramme.url) ||
            !q.preuves.every(id => hrefs.has(revision.sources[id].url))) throw Error(q.id + ' sources');
        box.querySelector('.qfooter .primary').click();
        if (document.querySelector('#resultbox h1').textContent !== '1/1') throw Error(q.id + ' result');
        document.querySelector('#resultbox button[onclick*="revision"]').click();
      }
    }""")
    # Keep one wrong answer and exercise the ordinary history, backup and missed modes.
    pg.locator('#revision-index').evaluate("el => el.parentElement.open = true")
    pg.locator('#revision-index button').first.click()
    question = pg.evaluate('quiz.items[0].id')
    wrong = pg.evaluate('quiz.items[0].options.findIndex(o => !o.correct)')
    pg.locator('#quizbox .opt').nth(wrong).click()
    btn(pg, '#quizbox .qfooter .primary')
    assert pg.locator('#resultbox h1').inner_text() == '0/1'
    expected = state(pg)
    assert question in expected['missed'] and expected['history'][0]['review'][0]['id'] == question
    nav(pg, 'saveview')
    with pg.expect_download() as download:
        btn(pg, '#saveview button[onclick="exportProgress()"]')
    pg.locator('#backupFile').set_input_files(download.value.path())
    pg.get_by_text('Sauvegarde restaurée.', exact=False).wait_for()
    assert state(pg) == expected
    nav(pg, 'practice')
    pg.locator('#history button').first.click()
    assert pg.locator('#resultbox details .evidence a').first.is_visible()
    btn(pg, '#resultbox .actions button:last-child')
    btn(pg, '#modes button[onclick="showReviewList(false)"]')
    btn(pg, '#reviewCollection button[onclick="reviewMissed()"]')
    assert active(pg)['items'][0]['id'] == question
    ctx.close()
    good('All 35 supplementary answer keys, dated attributions, programme and evidence links, eight tips, both supplementary series, resume, missed review, history and JSON backup')

    # A network failure reading the catalogue must never discard stored progress.
    ctx = browser.new_context(service_workers='block')
    pg = ctx.new_page()
    pg.add_init_script("""if (!localStorage.getItem('civicCROfficialFirst2026'))
      localStorage.setItem('civicCROfficialFirst2026', JSON.stringify({done:[2],history:[],missed:['RCR-20261127-M02']}));""")
    pattern = '**/revision-2026-11-27.json'
    pg.route(pattern, lambda route: route.abort())
    pg.goto(url)
    pg.locator('#startup-error button').wait_for()
    assert pg.evaluate("JSON.parse(localStorage.getItem('civicCROfficialFirst2026'))") == {
        'done':[2], 'history':[], 'missed':['RCR-20261127-M02']}
    pg.unroute(pattern)
    pg.get_by_role('button',name='Réessayer').click()
    ready(pg)
    assert state(pg)['done'] == [2] and state(pg)['missed'] == ['RCR-20261127-M02']
    ctx.close()
    good('Interrupted catalogue download preserves progress and the retry button recovers it')


def upgrade_from_v3(browser, folder, url, disconnect):
    # The workflow checks out the last production release beside the current tree.
    before_release = ROOT/'.prior-v3'
    assert (before_release/'index.html').is_file(), 'The v3 compatibility fixture is missing'
    current = {p.name for p in folder.iterdir() if p.is_file()}
    previous = {p.name for p in before_release.iterdir() if p.is_file() and not p.name.startswith('.')}
    for name in current - previous:
        (folder/name).unlink()
    for name in previous:
        shutil.copyfile(before_release/name, folder/name)
    ctx = browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True)
    try:
        pg = ctx.new_page()
        setup(pg,url); warm(pg)
        assert pg.locator('[data-nav="revision"]').count() == 0
        pg.locator('#daylist input').nth(2).check()
        nav(pg,'bank')
        pg.locator('#bankList button').first.click()
        btn(pg,'#quizbox .qfooter .primary')
        nav(pg,'practice')
        btn(pg,'#modes button[onclick="startMock()"]')
        pg.locator('#quizbox .opt').nth(2).click()
        btn(pg,'#quizbox .qfooter .primary')
        original = state(pg)
        assert original['done'] == [2] and original['history'] and original['missed']
        assert original['active']['index'] == 1 and len(original['active']['items']) == 40
        for name in current:
            shutil.copyfile(ROOT/name,folder/name)
        pg.evaluate("async () => (await navigator.serviceWorker.ready).update().then(() => true)")
        poll(pg, "async () => Boolean((await navigator.serviceWorker.getRegistration()).waiting)", timeout=25000)
        assert state(pg) == original and pg.locator('#revision').count() == 0
        old_tab = pg
        pg = ctx.new_page()
        pg.on('pageerror', lambda error: errors.append(str(error)))
        pg.on('dialog', lambda dialog: dialog.accept())
        pg.goto(url+'actualiser.html')
        pg.get_by_role('button', name='Actualiser et ouvrir l’application').click()
        pg.wait_for_url(url, timeout=25000)
        ready(pg); warm(pg)
        original = {**original, 'bookmarks': []}
        assert old_tab.locator('#revision').count() == 0
        poll(pg, """async () => {
          const r=await navigator.serviceWorker.getRegistration('/examen-civique-cr/');
          const names=(await caches.keys()).filter(n=>n.startsWith('examen-civique-cr:'));
          return r?.active?.state === 'activated' && !r.waiting && !r.installing && names.length===1 && names[0].endsWith(EXPECTED_RELEASE);
        }""".replace('EXPECTED_RELEASE', json.dumps(RELEASE)), timeout=25000)
        assert state(pg) == original and pg.locator('#quizbox .question').is_visible()
        nav(pg, 'bank')
        assert pg.get_by_role('button', name='Parcourir les 209 questions').is_visible()
        old_tab.close()
        with disconnect(ctx):
            nav(pg,'revision')
            assert pg.locator('#resumeRevision button').first.is_visible() and state(pg) == original
            pdf_header = pg.evaluate("""async () => {
              const response=await fetch(document.querySelector('#revision a[download]').href);
              return [response.ok,response.headers.get('Content-Type'),await (await response.blob()).slice(0,5).text()];
            }""")
            assert pdf_header == [True,'application/pdf','%PDF-'], pdf_header
            pg.get_by_role('button',name='Commencer les 21 situations').click()
            pg.locator('#quizbox .opt').first.click()
            new_state=state(pg)
            pg.reload();ready(pg)
            assert state(pg) == new_state and pg.locator('#quizbox .feedback .evidence').is_visible()
            nav(pg,'revision')
            assert pg.locator('#revision-tips details').count() == 8
        good('Explicit refresh with an old app tab open, the 209-question button visible and existing progress preserved online and offline')
    finally:
        ctx.close()
        for name in current:
            shutil.copyfile(ROOT/name,folder/name)


def main():
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as pw:
        temp=Path(directory)
        with site(temp) as (folder,url,disconnect):
            engine=getattr(pw,ENGINE)
            browser=engine.launch()
            print('TEST ENGINE',ENGINE,browser.version,flush=True)
            ctx=browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True)
            external=[];ctx.on('request',lambda r: external.append(r.url) if r.url.startswith(('http:','https:')) and not r.url.startswith(url) else None)
            pg=ctx.new_page();setup(pg,url);warm(pg)
            contents=json.loads(pg.locator('#payload').text_content())
            qmap={q['id']:q for q in contents['questions']}
            routes(pg,contents)
            distributions(pg)
            timing_and_scores(pg,qmap)
            content_checks(pg,contents)
            assert not external, 'Unexpected external requests from the app'
            assert not errors, str(errors[:3])
            good('No external requests during use and no uncaught page errors')
            ctx.close()
            layout(browser,url)
            fallback_checks(browser,url)
            two_tabs(browser,url)
            official_parcours_checks(browser,url)
            revision_checks(browser,url)
            upgrade_from_v3(browser,folder,url,disconnect)
            browser.close()
            persistence(engine,temp,folder,url,disconnect)
            assert not errors,str(errors[:5])
            good('Entire browser run completed without unhandled page errors')
            print('VALIDATION COMPLETE',ENGINE,len(SUCCESS),'groups',flush=True)


if __name__=='__main__':
    main()
