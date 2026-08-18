#!/usr/bin/env python
"""Export a data snapshot for docs/console.template.html.

The console is a static page with its data inlined, so it can be published
anywhere without a backend. Regenerate after a rebuild:

    uv run python scripts/export_console.py
    uv run python scripts/build_console.py
"""

import duckdb, json
from pathlib import Path
c = duckdb.connect('data/filingscope.duckdb', read_only=True)
P, PREV = '2026-03-31', '2025-12-31'
POS = "CASE WHEN d.classification='NEW' THEN coalesce(d.value_usd,0) WHEN d.classification='EXITED' THEN -coalesce(d.prev_value_usd,0) WHEN d.share_delta IS NOT NULL AND d.shares IS NOT NULL AND d.shares<>0 THEN d.share_delta*(CAST(d.value_usd AS DOUBLE)/d.shares) END"
VAL = "CASE WHEN d.value_delta_usd IS NOT NULL THEN d.value_delta_usd WHEN d.classification='NEW' THEN d.value_usd WHEN d.classification='EXITED' THEN -d.prev_value_usd END"

WANT = ['BERKSHIRE HATHAWAY','PERSHING SQUARE','TCI FUND','ELLIOTT INVESTMENT','TIGER GLOBAL',
        'BRIDGEWATER','APPALOOSA','DUQUESNE','AKUNA','PRICE T ROWE','BLACKROCK','HIRTLE',
        'FMR LLC','STATE STREET CORP','GATES FOUNDATION','EAGLE CAPITAL','CITADEL ADVISORS',
        'MILLENNIUM MANAGEMENT','RENAISSANCE TECHNOLOGIES','TWO SIGMA INVESTMENTS',
        'GREENLIGHT CAPITAL','THIRD POINT','LONE PINE','COATUE','VIKING GLOBAL','BAUPOST',
        'ARK INVESTMENT','SOROS FUND','ICAHN','SUSQUEHANNA INTERNATIONAL']

managers, holdings, changes = [], {}, {}
for want in WANT:
    r = c.execute("""SELECT mp.cik, mp.manager_name, mp.equity_value_usd, mp.option_value_usd,
             mp.equity_position_count, mp.option_position_count, mp.is_covered_by_affiliate,
             mp.value_scale, mp.staleness_days_min, mp.staleness_days_max, mp.quality_flags,
             mp.is_confidential_omitted, mp.filed_at,
             mc.new_count, mc.added_count, mc.held_count, mc.trimmed_count, mc.exited_count,
             mc.turnover_proxy, mc.turnover_shares, mc.top10_weight, mc.hhi,
             mc.effective_positions, mc.book_disappeared_reason,
             mc.split_corrupted_count, mc.identity_change_count
        FROM norm.manager_period mp
        LEFT JOIN mart.manager_change mc ON mc.cik=mp.cik AND mc.period=mp.period
        WHERE mp.period=? AND upper(mp.manager_name) LIKE ?
        ORDER BY mp.equity_value_usd DESC LIMIT 1""", [P, f'%{want}%']).fetchone()
    if not r: continue
    cik = r[0]
    managers.append({'cik':cik,'name':r[1],'equity':float(r[2] or 0),'optionValue':float(r[3] or 0),
        'positions':r[4],'optionLegs':r[5],'covered':bool(r[6]),'scale':r[7],
        'staleMin':r[8],'staleMax':r[9],'flags':list(r[10] or []),'confidential':bool(r[11]),
        'filed':str(r[12]),
        'new':r[13],'added':r[14],'held':r[15],'trimmed':r[16],'exited':r[17],
        'turnValue':float(r[18]) if r[18] is not None else None,
        'turnShares':float(r[19]) if r[19] is not None else None,
        'top10':float(r[20] or 0),'hhi':float(r[21] or 0),
        'effN':float(r[22]) if r[22] is not None else None,
        'gone':r[23],'splitFixed':r[24] or 0,'idFixed':r[25] or 0})
    holdings[cik] = [{'name':h[0],'cls':h[1],'leg':h[2],
        'w':float(h[3]) if h[3] is not None else None,'v':float(h[4] or 0),
        'sh':int(h[5] or 0),'px':float(h[6]) if h[6] is not None else None,'basis':h[7]}
        for h in c.execute("""SELECT display_name,title_of_class,leg,weight,value_usd,shares,implied_price,
                     option_value_basis
            FROM norm.position WHERE cik=? AND period=? ORDER BY value_usd DESC LIMIT 20""",[cik,P]).fetchall()]
    managers[-1]['basis'] = {b: n for b, n in c.execute(
        """SELECT coalesce(option_value_basis,'unknown'), count(*) FROM norm.position
             WHERE cik=? AND period=? AND leg<>'EQUITY' GROUP BY 1""", [cik, P]).fetchall()}
    changes[cik] = [{'name':x[0],'leg':x[1],'cls':x[2],
        'shD':int(x[3]) if x[3] is not None else None,
        'shPct':float(x[4]) if x[4] is not None else None,
        'pos':float(x[5]) if x[5] is not None else None,
        'price':float(x[6]) if x[6] is not None else None,
        'wD':float(x[7]) if x[7] is not None else None,
        'split':bool(x[8]),'idch':bool(x[9]),'prevCusip':x[10]}
        for x in c.execute(f"""SELECT d.display_name,d.leg,d.classification,d.share_delta,
              d.share_delta_pct,({POS}) AS pos,({VAL})-coalesce(({POS}),0) AS price,
              d.weight_delta,d.is_split_corrupted,d.is_identity_change,d.prev_cusip
            FROM mart.position_delta d WHERE d.cik=? AND d.period=?
            ORDER BY abs(coalesce(({POS}),0)) DESC, d.cusip LIMIT 14""",[cik,P]).fetchall()]

def screen(sql, params=()):
    return [{'name':r[0],'cusip':r[1],'now':r[2],'prev':r[3],'delta':r[4],
             'incr':r[5],'decr':r[6],'val':float(r[7] or 0)} for r in c.execute(sql, params).fetchall()]
BASE = """SELECT display_name,cusip,holder_count,prev_holder_count,holder_delta,buyers,sellers,value_delta_usd
          FROM mart.crowding WHERE period=DATE'2026-03-31' AND greatest(holder_count,prev_holder_count)>=%d %s
          ORDER BY %s LIMIT 8"""
CLEAN = "AND NOT coalesce(corporate_action_suspected,FALSE)"
out = {
 'period':P,'prevPeriod':PREV,'managers':managers,'holdings':holdings,'changes':changes,
 'incr':  screen(BASE % (25, CLEAN, "holder_delta DESC")),
 'decr':  screen(BASE % (25, CLEAN, "holder_delta ASC")),
 'decrRaw':screen(BASE % (25, "",   "holder_delta ASC")),
 'newCons':screen(BASE % (0, CLEAN+" AND holder_count>=20 AND prev_holder_count<=5", "holder_delta DESC")),
 'stats': {k: c.execute(q).fetchone()[0] for k,q in [
    ('managers', f"SELECT count(*) FROM norm.manager_period WHERE period='{P}'"),
    ('deltas',   f"SELECT count(*) FROM mart.position_delta WHERE period='{P}'"),
    ('newC',     f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND classification='NEW'"),
    ('addedC',   f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND classification='ADDED'"),
    ('heldC',    f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND classification='HELD'"),
    ('trimC',    f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND classification='TRIMMED'"),
    ('exitC',    f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND classification='EXITED'"),
    ('splitFix', f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND is_split_corrupted"),
    ('idFix',    f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND is_identity_change"),
    ('caFlag',   f"SELECT count(*) FROM mart.crowding WHERE period='{P}' AND corporate_action_suspected"),
    ('priceOnly',f"SELECT count(*) FROM mart.position_delta WHERE period='{P}' AND classification='HELD' AND share_delta=0"),
    ('securities',"SELECT count(*) FROM norm.security"),
 ]},
 'priceOnlyValue': float(c.execute(f"SELECT sum(abs(value_delta_usd)) FROM mart.position_delta WHERE period='{P}' AND classification='HELD' AND share_delta=0").fetchone()[0] or 0),
}
managers.sort(key=lambda m:-m['equity'])
Path('data/viz.json').write_text(json.dumps(out))
print(f"managers={len(managers)} bytes={len(json.dumps(out)):,}")
print(json.dumps(out['stats'], indent=1))
