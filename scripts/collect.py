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

def parse_member(c,tr):
    name=tr.locator('[ng-bind="racer.name"]').text_content().strip()
    club=tr.locator('[ng-bind="racer.club"]').text_content().strip()
    bib=c[2].strip()
    if not name or not bib: raise ValueError('Missing name or BIB')
    return {'id':'bib:'+bib,'name':name,'rank':rank(c[0]),'km':km(c[5]),'bib':bib,'club':club}

def parse_team(c):
    name=c[1].split('\n')[0].strip()
    if not name: raise ValueError('Empty team name')
    return {'id':norm(name),'name':name,'rank':rank(c[0]),'km':km(c[5]),'avg':km(c[6]),'registered':rank(c[2]),'completed':rank(c[4])}

def find_table(page,kind):
    custom=CFG[kind+'_table_selector']
    if custom: return page.locator(custom).first
    for t in page.locator('table').all():
        h=norm(t.locator('thead').text_content() if t.locator('thead').count() else t.locator('tr').first.text_content())
        if ('van dong vien' in h and 'ket qua' in h) if kind=='individual' else ('quang duong tb' in h and 'nhom' in h): return t
    raise RuntimeError('Cannot identify '+kind+' table; set selector in config.json')

def rows(table,kind):
    out=[]
    for tr in table.locator('tbody tr').all():
        c=[x.text_content().strip() for x in tr.locator('td').all()]
        if len(c)<(6 if kind=='individual' else 9): continue
        if not c[1] or '{{' in ''.join(c): continue
        out.append(parse_member(c,tr) if kind=='individual' else parse_team(c))
    return out

def next_button(table,kind):
    custom=CFG[kind+'_next_selector']
    model='scoreboard.currentPage' if kind=='individual' else 'clubScoreboard.currentPage'
    el=table.page.locator(custom or ('ul[ng-model="'+model+'"] .pagination-next a')).first
    return el if el.count() else None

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
        # Wait for Angular to settle before evaluating the last-page state.
        for _ in range(20):
            if not nxt.evaluate("e => !!e.closest('ul').classList.contains('ng-disabled')"): break
            page.wait_for_timeout(250)
        if nxt.get_attribute('disabled') is not None or nxt.evaluate("e => !!e.closest('.disabled,[aria-disabled=true]')"): break
        nxt.evaluate('e => e.click()')
        for _ in range(30):
            page.wait_for_timeout(500)
            new=rows(find_table(page,kind),kind)
            if new and tuple(x['id'] for x in new)!=fp: break
        else: raise RuntimeError('Timed out changing page')
    else: raise RuntimeError('Pagination limit exceeded')
    return list(seen.values())

def open_page(page):
    page.goto(CFG['url'],wait_until='domcontentloaded',timeout=60000)
    # The Angular tabs already render their result tables in the DOM, even when hidden.
    tab=page.locator('.nav-tabs li[index="3"] a').first
    if tab.count():
        try: tab.evaluate('e => e.click()')
        except Exception: pass
    for _ in range(90):
        try:
            if rows(find_table(page,'team'),'team') and rows(find_table(page,'individual'),'individual'): return
        except Exception: pass
        page.wait_for_timeout(500)
    print('PAGE:',page.url,page.title(),file=sys.stderr)
    for t in page.locator('table').all():
        print('HEAD:',t.locator('thead').text_content() if t.locator('thead').count() else '',file=sys.stderr)
    raise RuntimeError('Scoreboard did not load')

def get_members(page,people,target):
    return [x for x in people if norm(x['club'])==target['id']]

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
            opponent_members=[]; opponent_warning=None
            award_stats={}
            date_filter_probe=None
            try:
                open_page(page)
                # Read public date-filter metadata only; do not change the active filter.
                # A date option is not evidence of an athlete's actual activity time.
                try:
                    date_filter_probe=page.locator('select').evaluate_all("""els => els.map(e => ({
                      model: e.getAttribute('ng-model') || '',
                      label: e.getAttribute('aria-label') || e.getAttribute('title') || '',
                      options: Array.from(e.options).slice(0,80).map(o => ({label:o.textContent.trim(),value:o.value}))
                    })).filter(e => /date|time|period|day|range/i.test(e.model+' '+e.label) || e.options.some(o => /hôm nay|hôm qua|thời gian|\\d{1,2}[/.-]\\d{1,2}/i.test(o.label)))""")
                except Exception as e:
                    print('DATE FILTER PROBE:',str(e),file=sys.stderr)
                people=all_rows(page,'individual')
                # Only aggregate counts for other teams; do not publish their individual identities.
                for club in teams:
                    roster=get_members(page,people,club)
                    observed=len(roster)
                    registered=club.get('registered')
                    complete=registered is not None and observed==registered
                    award_stats[club['id']]={
                        'observed':observed,
                        'registered':registered,
                        'complete':complete,
                        'over150':sum(x['km']>150 for x in roster) if complete else None,
                        'atleast50':sum(x['km']>=50 for x in roster) if complete else None,
                    }
                expected=sum(x['registered'] or 0 for x in teams)
                print(f'Global scoreboard: {len(people)} rows / {expected} registered',file=sys.stderr)
                members=get_members(page,people,target)
                opponent=next((x for x in teams if x['id'].startswith('to doi 1:')),None)
                if opponent:
                    opponent_members=get_members(page,people,opponent)
                    if len(opponent_members)!=opponent['registered']:
                        opponent_warning=f'Team 1 roster incomplete: {len(opponent_members)} / {opponent["registered"]}'
                else:
                    opponent_warning='Team 1 not found in scoreboard'
                if target['registered'] is not None and len(members)!=target['registered']:
                    warning=f'Team roster incomplete: {len(members)} vs {target["registered"]} registered'; print(warning,file=sys.stderr)
                if not members: raise RuntimeError('No target members')
            except Exception as e:
                members=[]; warning=str(e); opponent_members=[]; opponent_warning=str(e); print('MEMBER WARNING:',warning,file=sys.stderr)
                (ROOT/'debug.html').write_text(page.content())
                page.screenshot(path=str(ROOT/'debug.png'),full_page=True)
            if not CFG['publish_member_names']:
                for x in members:
                    anon=hashlib.sha256(x['id'].encode()).hexdigest()[:10]
                    x.update(id=anon,name='VĐV '+anon[:6],bib=None)
            # Keep stable IDs for comparison, without republishing opponent BIB numbers.
            for x in opponent_members:
                anon=hashlib.sha256(x['id'].encode()).hexdigest()[:16]
                x['id']='athlete:'+anon
                x.pop('bib',None)
                if not CFG['publish_member_names']: x['name']='VĐV '+anon[:6]
            return {'at':datetime.now(TZ).isoformat(timespec='seconds'),'teams':teams,'members':members,'target_id':target['id'],'member_warning':warning,'opponent_members':opponent_members,'opponent_warning':opponent_warning,'award_stats':award_stats,'date_filter_probe':date_filter_probe}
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
