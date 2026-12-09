import json, re, unicodedata, sys, hashlib
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
CFG=json.loads((ROOT/'config.json').read_text())
TZ=ZoneInfo('Asia/Ho_Chi_Minh')
DATA=ROOT/'site/data'; DATA.mkdir(exist_ok=True)

def norm(s):
    return ' '.join(''.join(c for c in unicodedata.normalize('NFD',s.lower().replace('đ','d')) if unicodedata.category(c)!='Mn').split())

def km(s):
    m=re.search(r'-?\d[\d.,\u00a0 ]*',s.strip())
    if not m: raise ValueError('Missing numeric cell: '+s)
    n=m.group().strip().replace(' ','').replace('\u00a0','')
    if ',' in n and '.' in n:
        n=n.replace('.','').replace(',','.') if n.rfind(',')>n.rfind('.') else n.replace(',','')
    elif ',' in n: n=n.replace(',','.')
    return float(n)

def rank(s):
    m=re.search(r'\d+',s)
    return int(m.group()) if m else None

def parse_member(c):
    name=c[1].split('\n')[0].strip()
    bib=re.search(r'\bBIB\s*[:#]?\s*([\w-]+)',c[1],re.I)
    if not name: raise ValueError('Empty member name')
    return {'id':'bib:'+bib[1] if bib else 'name:'+norm(name),'name':name,'rank':rank(c[0]),'km':km(c[4]),'bib':bib[1] if bib else None}

def parse_team(c):
    name=c[1].split('\n')[0].strip()
    if not name: raise ValueError('Empty team name')
    return {'id':norm(name),'name':name,'rank':rank(c[0]),'km':km(c[5]),'avg':km(c[6]),'registered':rank(c[2]),'completed':rank(c[4])}

def find_table(page,kind):
    custom=CFG[kind+'_table_selector']
    if custom: return page.locator(custom).first
    for t in page.locator('table').all():
        if not t.is_visible(): continue
        h=norm(t.locator('thead').inner_text() if t.locator('thead').count() else t.locator('tr').first.inner_text())
        if ('van dong vien' in h and 'ket qua' in h) if kind=='individual' else ('quang duong tb' in h and 'nhom' in h): return t
    raise RuntimeError('Cannot identify '+kind+' table; set selector in config.json')

def rows(table,kind):
    out=[]
    for tr in table.locator('tbody tr').all():
        if not tr.is_visible(): continue
        c=[x.inner_text().strip() for x in tr.locator('td').all()]
        if len(c)<(5 if kind=='individual' else 9): continue
        if not c[1] or '{{' in ''.join(c): continue
        out.append(parse_member(c) if kind=='individual' else parse_team(c))
    return out

def next_button(table,kind):
    custom=CFG[kind+'_next_selector']
    if custom: return table.page.locator(custom).first
    for depth in range(1,6):
        parent=table.locator('xpath='+ '/'.join(['..']*depth))
        if parent.locator('table').count()>1: break
        for selector in ['.pagination li.next a','.pagination .pagination-next a','[rel=next]','button[aria-label="Next"]','a[aria-label="Next"]','.pagination a','.pagination button']:
            for el in parent.locator(selector).all():
                if not el.is_visible(): continue
                if selector in ['.pagination a','.pagination button'] and norm(el.inner_text()) not in ['next','sau','tiep','tiep theo','›','»','>','→']: continue
                return el
    return None

def all_rows(page,kind):
    seen={}; fingerprints=set()
    for _ in range(100):
        table=find_table(page,kind)
        batch=rows(table,kind)
        if not batch: raise RuntimeError('Empty '+kind+' table')
        fp=tuple(x['id'] for x in batch)
        if fp in fingerprints: raise RuntimeError('Pagination did not advance')
        fingerprints.add(fp)
        for x in batch:
            if x['id'] in seen: raise RuntimeError('Duplicate ID across rows: '+x['id'])
            seen[x['id']]=x
        nxt=next_button(table,kind)
        if nxt is None: break
        if nxt.is_disabled() or nxt.get_attribute('aria-disabled')=='true' or nxt.evaluate("e => !!e.closest('.disabled,[aria-disabled=true]')"): break
        nxt.click()
        for _ in range(30):
            page.wait_for_timeout(500)
            new=rows(find_table(page,kind),kind)
            if new and tuple(x['id'] for x in new)!=fp: break
        else: raise RuntimeError('Timed out changing page')
    else: raise RuntimeError('Pagination limit exceeded')
    return list(seen.values())

def open_page(page):
    page.goto(CFG['url'],wait_until='domcontentloaded',timeout=60000)
    for loc in page.get_by_text('Kết quả',exact=True).all():
        if loc.is_visible() and loc.evaluate("e=>!!e.closest('a,button,[role=tab]')"):
            loc.click(); break
    for _ in range(60):
        try:
            if rows(find_table(page,'team'),'team'): return
        except Exception: pass
        page.wait_for_timeout(500)
    raise RuntimeError('Scoreboard did not load')

def get_members(page,people,target):
    names={norm(s) for s in CFG['member_names']}; bibs={str(s) for s in CFG['member_bibs']}
    if names or bibs:
        selected=[x for x in people if norm(x['name']) in names or x['bib'] in bibs]
        if names-{norm(x['name']) for x in selected} or bibs-{x['bib'] for x in selected}: raise RuntimeError('Roster entries missing from global scoreboard')
        return selected
    open_page(page)
    for sel in page.locator(CFG['team_filter_selector'] or 'select').all():
        if not sel.is_visible(): continue
        for opt in sel.locator('option').all():
            if norm(CFG['target_team']) in norm(opt.inner_text()):
                sel.select_option(value=opt.get_attribute('value'))
                page.wait_for_timeout(2500)
                filtered=all_rows(page,'individual')
                if len(filtered)>=len(people): raise RuntimeError('Team filter did not narrow overall table')
                ids={x['id'] for x in filtered}
                selected=[x for x in people if x['id'] in ids]
                if len(selected)!=len(ids): raise RuntimeError('Filtered athletes cannot match overall leaderboard')
                return selected
    raise RuntimeError('No team dropdown discovered. Set member_bibs or member_names in config.json after checking official roster.')

def collect():
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True)
        page=browser.new_page(locale='vi-VN',timezone_id='Asia/Ho_Chi_Minh')
        try:
            open_page(page)
            teams=all_rows(page,'team')
            matches=[x for x in teams if norm(CFG['target_team']) in x['id']]
            if len(matches)!=1: raise RuntimeError('Target team not uniquely identified')
            target=matches[0]
            members=[]; warning=None
            try:
                open_page(page)
                people=all_rows(page,'individual')
                expected=sum(x['registered'] or 0 for x in teams)
                if expected and len(people)<expected: raise RuntimeError(f'Global table incomplete: {len(people)} rows vs {expected} registered in teams. Check pagination or source exclusions.')
                members=get_members(page,people,target)
                if target['registered'] is not None and len(members)!=target['registered']:
                    raise RuntimeError(f'Team roster incomplete: {len(members)} vs {target["registered"]} registered')
                if not members: raise RuntimeError('No target members')
            except Exception as e:
                members=[]; warning=str(e); print('MEMBER WARNING:',warning,file=sys.stderr)
            if not CFG['publish_member_names']:
                for x in members:
                    anon=hashlib.sha256(x['id'].encode()).hexdigest()[:10]
                    x.update(id=anon,name='VĐV '+anon[:6],bib=None)
            return {'at':datetime.now(TZ).isoformat(timespec='seconds'),'teams':teams,'members':members,'target_id':target['id'],'member_warning':warning}
        except Exception:
            page.screenshot(path=str(ROOT/'debug.png'),full_page=True)
            (ROOT/'debug.html').write_text(page.content())
            raise
        finally: browser.close()

def main():
    snap=collect()
    file=DATA/'history.json'
    hist=json.loads(file.read_text()) if file.exists() else []
    hist.append(snap)
    file.write_text(json.dumps(hist,ensure_ascii=False,separators=(',',':')))
    (DATA/'latest.json').write_text(json.dumps(snap,ensure_ascii=False,indent=2))
    print('Saved',snap['at'],len(snap['teams']),'teams;',len(snap['members']),'members')
if __name__=='__main__': main()
