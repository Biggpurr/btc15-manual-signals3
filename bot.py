"""BTC 15m research dashboard. Cloud manual signals and optional manual paper observations only."""
import base64, datetime as dt, hmac, json, math, os, re, socket, sqlite3, statistics, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen

KALSHI = 'https://external-api.kalshi.com/trade-api/v2'
COINBASE = 'https://api.exchange.coinbase.com/products/BTC-USD'
SERIES = 'KXBTC15M'
POLL = 8
FEE_BUFFER = .03  # assumed per-contract fee, not an exchange fee quote
DB = os.environ.get('BOT_DB', str(Path(__file__).with_name('paper.sqlite3')))
PASSWORD = os.environ.get('BOT_PASSWORD', '')
LOCK = threading.RLock()
STATE = {'signal':'WAIT','reason':'Starting; waiting for market data.','updated':0,'mode':'manual'}

def get(url, params=None):
    if params: url += '?' + urlencode(params)
    req = Request(url, headers={'User-Agent':'BTC15Research/1.0','Accept':'application/json','Cache-Control':'no-cache'})
    with urlopen(req, timeout=7) as r:
        return json.load(r)

def ts(s):
    return dt.datetime.fromisoformat(s.replace('Z','+00:00')).timestamp()

def num(x):
    try:
        v=float(x)
        return v if math.isfinite(v) else None
    except (TypeError,ValueError): return None

def target(m):
    v=num(m.get('floor_strike'))
    if v is not None and v>0: return v
    for k in ('yes_sub_title','subtitle','title','rules_primary'):
        s=m.get(k) or ''
        match=re.search(r'(?:target\s+price|strike\s+price)\s*:?\s*\$?\s*([\d,]+(?:\.\d+)?)',s,re.I)
        if match:
            v=num(match.group(1).replace(',',''))
            if v and v>0: return v
    return None

def price(m, key):
    v=num(m.get(key+'_dollars'))
    if v is None:
        v=num(m.get(key)); v=v/100 if v is not None else None
    return v if v is not None and 0<=v<=1 else None

def select_market(markets, now):
    valid=[]
    for m in markets:
        try:
            if (m.get('ticker','').startswith(SERIES+'-') and m.get('status') in ('active','open')
                and ts(m['open_time'])<=now<ts(m['close_time']) and ts(m['close_time'])-now<=900):
                valid.append(m)
        except (KeyError,ValueError,TypeError): continue
    return min(valid,key=lambda m:ts(m['close_time'])) if valid else None

def ema(values, n):
    out=values[0]; a=2/(n+1)
    for v in values[1:]: out=a*v+(1-a)*out
    return out

WHALE_MIN_USD = 50000  # per executed fill, not identified wallet
FLOW_WINDOW = 60

def trade_flow(rows, now):
    """Coinbase reports maker side; invert it for aggressive flow."""
    out={'status':'Unavailable','buy':None,'sell':None,'net':None,'count':0,'imbalance':None,'threshold':WHALE_MIN_USD,'window':FLOW_WINDOW}
    if not isinstance(rows,list): return out
    clean={}
    for r in rows:
        try:
            t=ts(r['time']); p=num(r['price']); q=num(r['size']); side=r['side']; ident=int(r['trade_id'])
            if p is not None and q is not None and p>0 and q>0 and side in ('buy','sell') and t<=now+2 and math.isfinite(p*q):
                clean[ident]=(t,p*q,side)
        except (KeyError,ValueError,TypeError,OverflowError): continue
    if not clean: return out
    times=[v[0] for v in clean.values()]
    if max(times)<now-20: return out
    recent=[v for v in clean.values() if now-FLOW_WINDOW<=v[0]<=now]
    if not recent: return out
    buys=sum(v[1] for v in recent if v[2]=='sell' and v[1]>=WHALE_MIN_USD)
    sells=sum(v[1] for v in recent if v[2]=='buy' and v[1]>=WHALE_MIN_USD)
    total=buys+sells
    if not math.isfinite(total): return out
    out.update(status='Complete' if min(times)<=now-FLOW_WINDOW else 'Partial sample',buy=round(buys,2),sell=round(sells,2),net=round(buys-sells,2),count=sum(v[1]>=WHALE_MIN_USD for v in recent),imbalance=(buys-sells)/total if total else 0)
    return out

def flip_assessment(p,strike,left,sigma,momentum,fast,slow,closes,fakeup,fakedown,flow):
    if strike is None: return {'score':None,'level':'Unknown','side':None,'reasons':['Target unavailable']}
    side=1 if p>=strike else -1
    distance=abs(p-strike)/max(1,sigma*math.sqrt(max(left/60,.5)))
    score=0; reasons=[]
    if distance<.5: score+=45; reasons.append('Very close to target')
    elif distance<1: score+=30; reasons.append('Within one volatility unit of target')
    elif distance<2: score+=15; reasons.append('Target within recent volatility range')
    if side*momentum < -sigma*.2: score+=20; reasons.append('Momentum against current side')
    if side*(fast-slow)<0: score+=10; reasons.append('EMA trend against current side')
    if (side==1 and fakeup) or (side==-1 and fakedown): score+=20; reasons.append('Adverse fakeout')
    crosses=sum((a>=strike)!=(b>=strike) for a,b in zip(closes[-6:],closes[-5:]))
    if crosses>=2: score+=15; reasons.append('Repeated target crossings')
    if left<=300 and distance<1: score+=10; reasons.append('Late market near target')
    if left<=60: score+=15; reasons.append('Settlement averaging window')
    if flow and flow.get('status')=='Complete' and side*flow['imbalance']<=-.5 and abs(flow['net'])>=WHALE_MIN_USD:
        score+=25; reasons.append('Large aggressive trades against current side')
    score=min(100,score)
    return {'score':score,'level':'HIGH' if score>=60 else 'MODERATE' if score>=30 else 'LOW','side':'YES' if side==1 else 'NO','reasons':reasons or ['No major reversal factors flagged']}

def analyze(m, raw, tick, now, flow=None):
    # Coinbase data is a proxy, not Kalshi's official settlement index.
    p=num(tick.get('price'))
    if p is None or p<=0: raise ValueError('Missing BTC spot price')
    tick_age=now-ts(tick['time'])
    if not -10<=tick_age<=25: raise ValueError('BTC ticker is stale or clock is out of sync')
    by_time={}
    for row in raw:
        if len(row)<5: continue
        t,lo,hi,op,cl=map(float,row[:5])
        if all(map(math.isfinite,(t,lo,hi,op,cl))) and 0<lo<=min(op,cl)<=max(op,cl)<=hi and t+60<=now:
            by_time[t]=(t,lo,hi,op,cl)
    candles=sorted(by_time.values())[-60:]
    if len(candles)<30 or not 0<=now-(candles[-1][0]+60)<=120 or any(b[0]-a[0]!=60 for a,b in zip(candles[-30:],candles[-29:])):
        # zip last 30 vs last 29 checks consecutive timestamps
        raise ValueError('Insufficient, stale or gapped one-minute candles')
    closes=[c[4] for c in candles]
    zone=candles[-13:-1]; support=min(c[1] for c in zone); resistance=max(c[2] for c in zone)
    last=candles[-1]; fast=ema(closes,5); slow=ema(closes,13)
    returns=[b-a for a,b in zip(closes[-26:],closes[-25:])]
    sigma=max(statistics.stdev(returns),p*.00015,1)
    momentum=(p-closes[-3])/3
    trend='Bullish' if fast>slow and momentum>0 else 'Bearish' if fast<slow and momentum<0 else 'Mixed'
    fakeup=(last[2]>resistance and last[4]<=resistance) or (last[4]>resistance and p<resistance)
    fakedown=(last[1]<support and last[4]>=support) or (last[4]<support and p>support)
    breakout='Confirmed up' if last[4]>resistance and p>resistance else 'Confirmed down' if last[4]<support and p<support else 'Testing up' if p>resistance else 'Testing down' if p<support else 'Inside zone'
    if fakeup: breakout='Possible upside fakeout'
    if fakedown: breakout='Possible downside fakeout' if not fakeup else 'Two-sided fakeout'
    strike=target(m); left=ts(m['close_time'])-now
    yes_ask=price(m,'yes_ask'); no_ask=price(m,'no_ask'); yes_bid=price(m,'yes_bid'); no_bid=price(m,'no_bid')
    out={'signal':'WAIT','reason':'Waiting for valid target and quotes','market':m['ticker'],'title':m.get('title','BTC 15m'),
         'close':ts(m['close_time']),'spot':p,'strike':strike,'yes_ask':yes_ask,'no_ask':no_ask,'yes_bid':yes_bid,'no_bid':no_bid,
         'support':support,'resistance':resistance,'trend':trend,'breakout':breakout,'reversal':'None flagged','probability':None,'strength':None,'edge':None,
         'candles':[[int(c[0]),c[4]] for c in candles[-30:]]+[[int(now),p]],'updated':now,'source':'Coinbase spot proxy / Kalshi quotes'}
    out['flow']=flow if flow is not None else trade_flow(None,now)
    out['flip']=flip_assessment(p,strike,left,sigma,momentum,fast,slow,closes,fakeup,fakedown,flow)
    if strike is None: return out
    if left<=300:
        if (p>strike and momentum< -sigma*.2) or (p<strike and momentum>sigma*.2) or fakeup or fakedown:
            out['reversal']='Watch: momentum / fakeout against current side'
        elif abs(p-strike)<sigma*math.sqrt(max(left/60,1)):
            out['reversal']='Watch: price near strike'
    if left>60:
        lean_horizon=max((left-30)/60,.5)
        lean_drift=max(-sigma*.25,min(sigma*.25,momentum*.25))
        lean_z=(p+lean_drift*lean_horizon-strike)/(sigma*math.sqrt(lean_horizon)+p*.00015)
        lean_prob=max(.03,min(.97,.5*(1+math.erf(lean_z/math.sqrt(2)))))
        out['directional_lean']='YES' if lean_prob>=.55 else 'NO' if lean_prob<=.45 else 'NEUTRAL'
        out['lean_estimate']=round(lean_prob,4)
    if left<=60:
        out['reason']='Final 60 seconds: settlement-index averaging risk; signals paused.'; return out
    if left>720:
        out['reason']='Opening three minutes: collecting evidence.'; return out
    # Heuristic normal approximation for terminal price. Not calibrated and not a settlement forecast.
    horizon=max((left-30)/60,.5)
    drift=max(-sigma*.25,min(sigma*.25,momentum*.25))
    z=(p+drift*horizon-strike)/(sigma*math.sqrt(horizon)+p*.00015)
    prob=max(.03,min(.97,.5*(1+math.erf(z/math.sqrt(2)))))
    out['probability']=round(prob,4); out['strength']=round(abs(prob-.5)*200)
    if None in (yes_ask,no_ask,yes_bid,no_bid) or not (0<yes_ask<1 and 0<no_ask<1 and yes_bid<=yes_ask and no_bid<=no_ask):
        out['reason']='Missing or invalid two-sided quotes.'; return out
    edges={'YES':prob-yes_ask-FEE_BUFFER,'NO':1-prob-no_ask-FEE_BUFFER}
    side=max(edges,key=edges.get); edge=edges[side]; out['edge']=round(edge,4)
    spread=(yes_ask-yes_bid) if side=='YES' else (no_ask-no_bid)
    if spread>.06: out['reason']='Spread exceeds 6¢.'
    elif edge<.08: out['reason']='Model advantage below 8¢ after assumed fees.'
    elif (side=='YES' and (prob<.65 or trend!='Bullish' or fakeup)) or (side=='NO' and (prob>.35 or trend!='Bearish' or fakedown)):
        out['reason']='Direction, strength or fakeout filter disagrees.'
    elif flow is not None and flow.get('status')!='Complete': out['reason']='Large-trade feed incomplete or unavailable; waiting for coverage.'
    elif out['flip']['level']=='HIGH': out['reason']='High flip risk; signal withheld.'
    elif flow is not None and (1 if side=='YES' else -1)*flow['imbalance']<=-.5 and abs(flow['net'])>=WHALE_MIN_USD: out['reason']='Large aggressive trade flow opposes candidate signal.'
    elif out['reversal']!='None flagged': out['reason']='Reversal risk flagged.'
    else: out['signal']=side; out['reason']='Heuristic filters aligned; research signal only.'
    return out

def snapshot():
    start=time.time()
    m=select_market(get(KALSHI+'/markets',{'series_ticker':SERIES,'status':'open','limit':100}).get('markets',[]),time.time())
    if m is None: raise ValueError('No active BTC 15-minute market found')
    # Get recent candles and a fresh spot quote; market quote fetched first, total age capped.
    raw=get(COINBASE+'/candles',{'granularity':60,'start':dt.datetime.fromtimestamp(start-7200,dt.timezone.utc).isoformat(),'end':dt.datetime.fromtimestamp(start,dt.timezone.utc).isoformat()})
    try: trades=get(COINBASE+'/trades',{'limit':1000})
    except Exception: trades=None
    tick=get(COINBASE+'/ticker')
    now=time.time()
    if now-start>12 or ts(m['close_time'])<=now: raise ValueError('Data fetch slow or market expired')
    s=analyze(m,raw,tick,now,trade_flow(trades,now))
    s['quote_time']=start
    return s

def connect():
    con=sqlite3.connect(DB,timeout=10); con.row_factory=sqlite3.Row; return con

def track_original_call(s):
    market=s.get('market'); now=s.get('updated',0); end=s.get('close',0)
    if not market or not now or end<=now: return
    lean=s.get('directional_lean') if end-now>60 else None
    signal=s.get('signal')
    with connect() as c:
        c.execute('INSERT OR IGNORE INTO original_calls(ticker,close) VALUES(?,?)',(market,end))
        r=dict(c.execute('SELECT * FROM original_calls WHERE ticker=?',(market,)).fetchone())
        if lean in ('YES','NO'):
            if r['original'] is None:
                r.update(original=lean,original_time=now,original_estimate=s.get('lean_estimate'))
            if r['last_direction'] and r['last_direction']!=lean: r['flips']+=1
            r['last_direction']=lean
        if signal in ('YES','NO') and end-now>60 and r['first_signal'] is None:
            r.update(first_signal=signal,first_signal_time=now)
        c.execute('UPDATE original_calls SET original=?,original_time=?,original_estimate=?,last_direction=?,flips=?,first_signal=?,first_signal_time=? WHERE ticker=?',
                  (r['original'],r['original_time'],r['original_estimate'],r['last_direction'],r['flips'],r['first_signal'],r['first_signal_time'],market))
    s['original_call']={k:r[k] for k in ('original','original_time','original_estimate','flips','first_signal','first_signal_time')}

def init_db():
    Path(DB).parent.mkdir(parents=True,exist_ok=True)
    with connect() as c:
        c.execute('CREATE TABLE IF NOT EXISTS original_calls (ticker TEXT PRIMARY KEY, close REAL NOT NULL, original TEXT, original_time REAL, original_estimate REAL, last_direction TEXT, flips INTEGER NOT NULL DEFAULT 0, first_signal TEXT, first_signal_time REAL)')
        cols={r['name'] for r in c.execute('PRAGMA table_info(original_calls)')}
        if 'result' not in cols: c.execute('ALTER TABLE original_calls ADD COLUMN result TEXT')
        if 'settled_at' not in cols: c.execute('ALTER TABLE original_calls ADD COLUMN settled_at REAL')
        c.execute('CREATE TABLE IF NOT EXISTS paper (ticker TEXT PRIMARY KEY, side TEXT NOT NULL, entry REAL NOT NULL, fee REAL NOT NULL, opened REAL NOT NULL, close REAL NOT NULL, result TEXT, pnl REAL)')

def record(s):
    if s.get('signal') not in ('YES','NO') or time.time()-s.get('quote_time',s.get('updated',0))>20 or s.get('close',0)-time.time()<=60:
        return False,'No fresh eligible paper signal.'
    side=s['signal']; entry=s['yes_ask' if side=='YES' else 'no_ask']
    with connect() as c:
        cur=c.execute('INSERT OR IGNORE INTO paper(ticker,side,entry,fee,opened,close) VALUES(?,?,?,?,?,?)',(s['market'],side,entry,FEE_BUFFER,time.time(),s['close']))
        return (True,'Paper observation saved.') if cur.rowcount else (False,'Already logged this market.')

CALL_RESULT_LOCK=threading.Lock()
CALL_RESULT_CACHE={}
CALL_RESULT_LAST=0.0
CALL_RETRY_AFTER={}

def official_call_result(ticker):
    # Shared, bounded cache; do not let public clients make arbitrary requests.
    global CALL_RESULT_LAST
    if not isinstance(ticker,str) or not re.fullmatch(r'KXBTC15M-[A-Z0-9-]{3,60}',ticker): return None
    with CALL_RESULT_LOCK:
        now=time.time()
        if ticker in CALL_RESULT_CACHE: return CALL_RESULT_CACHE[ticker]
        if now-CALL_RESULT_LAST<1: return None
        CALL_RESULT_LAST=now
    m=get(KALSHI+'/markets/'+quote(ticker,safe='')).get('market',{})
    if m.get('ticker')!=ticker or m.get('status') not in ('finalized','settled'): return None
    result=str(m.get('result','')).upper()
    if result not in ('YES','NO'): return None
    with CALL_RESULT_LOCK:
        if len(CALL_RESULT_CACHE)>=4096: CALL_RESULT_CACHE.pop(next(iter(CALL_RESULT_CACHE)))
        CALL_RESULT_CACHE[ticker]=result
    return result

def settle_original_calls():
    now=time.time()
    with connect() as c:
        rows=c.execute('SELECT ticker FROM original_calls WHERE original IN (\'YES\',\'NO\') AND result IS NULL AND close<=? ORDER BY close',(now,)).fetchall()
    # Rotate around not-yet-final results, so a stuck market cannot block newer ones.
    eligible=[r['ticker'] for r in rows if CALL_RETRY_AFTER.get(r['ticker'],0)<=now][:12]
    for ticker in eligible:
        CALL_RETRY_AFTER[ticker]=time.time()+120
        try:
            result=official_call_result(ticker)
            if result:
                with connect() as c: c.execute('UPDATE original_calls SET result=?,settled_at=? WHERE ticker=? AND result IS NULL',(result,time.time(),ticker))
                CALL_RETRY_AFTER.pop(ticker,None)
        except Exception: pass
        # Public API rate limit and shared query throttle.
        time.sleep(1.1)

def call_record_history():
    with connect() as c:
        rows=[dict(r) for r in c.execute('SELECT ticker,close,original,original_time,result FROM original_calls WHERE original IN (\'YES\',\'NO\') ORDER BY close DESC LIMIT 300')]
        stats=dict(c.execute("SELECT count(*) AS total, coalesce(sum(CASE WHEN result=original THEN 1 ELSE 0 END),0) AS wins, coalesce(sum(CASE WHEN result IN ('YES','NO') AND result!=original THEN 1 ELSE 0 END),0) AS losses FROM original_calls WHERE original IN ('YES','NO')").fetchone())
    stats['pending']=stats['total']-stats['wins']-stats['losses']
    return rows,stats

def settle():
    with connect() as c:
        rows=c.execute('SELECT * FROM paper WHERE result IS NULL AND close<? ORDER BY close LIMIT 10',(time.time(),)).fetchall()
    for r in rows:
        try:
            m=get(KALSHI+'/markets/'+quote(r['ticker'],safe='')).get('market',{})
            result=m.get('result')
            if m.get('status') not in ('finalized','settled') or result not in ('yes','no'): continue
            pnl=(1 if result.upper()==r['side'] else 0)-r['entry']-r['fee']
            with connect() as c: c.execute('UPDATE paper SET result=?,pnl=? WHERE ticker=?',(result.upper(),round(pnl,4),r['ticker']))
        except Exception: continue

def history():
    with connect() as c:
        rows=[dict(r) for r in c.execute('SELECT * FROM paper ORDER BY opened DESC LIMIT 30')]
        stats=dict(c.execute('SELECT count(*) AS total, count(result) AS settled, coalesce(sum(CASE WHEN side=result THEN 1 ELSE 0 END),0) AS wins, coalesce(sum(pnl),0) AS pnl FROM paper').fetchone())
    return rows,stats

def worker():
    last_settle=0
    while True:
        start=time.time()
        try: s=snapshot()
        except Exception as e: s={'signal':'WAIT','reason':'Data unavailable: '+str(e)[:180],'updated':0,'source':'No fresh data'}
        try: track_original_call(s)
        except Exception as e: s['original_call_error']='Tracking unavailable: '+str(e)[:100]
        with LOCK:
            STATE.clear(); STATE.update(s,mode='manual')
        if time.time()-last_settle>45:
            # Settlement runs separately so a slow endpoint cannot block new market snapshots.
            if not any(t.name=='paper-settlement' for t in threading.enumerate()):
                threading.Thread(target=settle,name='paper-settlement',daemon=True).start()
            if not any(t.name=='call-settlement' for t in threading.enumerate()):
                threading.Thread(target=settle_original_calls,name='call-settlement',daemon=True).start()
            last_settle=time.time()
        time.sleep(max(1,POLL-(time.time()-start)))

class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        if not PASSWORD: return True
        expected='Basic '+base64.b64encode(('bot:'+PASSWORD).encode()).decode()
        if hmac.compare_digest(self.headers.get('Authorization',''),expected): return True
        self.send_response(401); self.send_header('WWW-Authenticate','Basic realm="BTC research"'); self.end_headers(); return False
    def send(self,data,typ='application/json',status=200):
        if typ=='application/json': data=json.dumps(data,allow_nan=False).encode()
        self.send_response(status); self.send_header('Content-Type',typ); self.send_header('Content-Length',str(len(data))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('X-Frame-Options','DENY'); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.path=='/health': return self.send({'status':'ok'})
        if not self.authorized(): return
        if self.path=='/': return self.send(Path(__file__).with_name('index.html').read_bytes(),'text/html; charset=utf-8')
        if self.path.startswith('/api/call-result/'):
            ticker=self.path[len('/api/call-result/'):]
            try: result=official_call_result(ticker)
            except Exception: result=None
            return self.send({'ticker':ticker,'result':result})
        if self.path=='/api/state':
            with LOCK: s=dict(STATE)
            if time.time()-s.get('quote_time',s.get('updated',0))>20 or s.get('close',0)-time.time()<=60:
                s['signal']='WAIT'
                if s.get('updated') and time.time()-s.get('quote_time',s['updated'])>20: s['reason']='Market quote stale; waiting for fresh data.'
                elif s.get('close') and s['close']-time.time()<=60: s['reason']='Final minute or market expired; signals paused.'
            s['history'],s['stats']=history()
            s['call_history'],s['call_stats']=call_record_history(); return self.send(s)
        self.send({'error':'Not found'},status=404)
    def do_POST(self):
        if not self.authorized(): return
        # Custom header + no CORS blocks cross-site form submissions.
        if self.headers.get('X-Bot-Action')!='paper': return self.send({'error':'Invalid action header'},status=403)
        with LOCK:
            if self.path=='/api/record':
                ok,msg=record(STATE); return self.send({'message':msg},status=200 if ok else 409)
        self.send({'error':'Not found'},status=404)
    def log_message(self,*args): pass

def main():
    if len(PASSWORD)<16: raise SystemExit('Set BOT_PASSWORD to a unique password of at least 16 characters.')
    init_db(); threading.Thread(target=worker,daemon=True).start()
    port=int(os.environ.get('PORT','8765')); host=os.environ.get('BOT_HOST','0.0.0.0')
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s: s.connect(('8.8.8.8',80)); ip=s.getsockname()[0]
    except OSError: ip='YOUR-PC-IP'
    print(f'BTC 15m manual signal bot: http://localhost:{port} | Phone on same Wi-Fi: http://{ip}:{port}',flush=True)
    print('No real orders. Ctrl+C stops the bot.',flush=True)
    ThreadingHTTPServer((host,port),Handler).serve_forever()

if __name__=='__main__': main()
