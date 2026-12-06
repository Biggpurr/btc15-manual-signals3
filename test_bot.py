import datetime as dt, tempfile, time, unittest, threading, json
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import bot

def iso(t): return dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat()
def fixture(now, side='YES', left=360):
    end=int(now//60)*60
    direction=1 if side=='YES' else -1
    candles=[]
    for i in range(60):
        p=60000+direction*i*4
        candles.append([end-(60-i)*60,p-3,p+3,p-direction*2,p,1])
    p=candles[-1][4]+direction*5
    m={'ticker':'KXBTC15M-TEST','status':'active','open_time':iso(now-900+left),'close_time':iso(now+left),'floor_strike':p-direction*100,'yes_ask_dollars':'0.50','no_ask_dollars':'0.50','yes_bid_dollars':'0.48','no_bid_dollars':'0.48'}
    return m,candles,{'price':str(p),'time':iso(now)}

class TestBot(unittest.TestCase):
    def setUp(self): self.now=time.time()
    def test_yes_no(self):
        for side in ('YES','NO'):
            s=bot.analyze(*fixture(self.now,side),self.now)
            self.assertEqual(s['signal'],side,s)
    def test_last_minute_and_open(self):
        for left in (30,800):
            self.assertEqual(bot.analyze(*fixture(self.now,left=left),self.now)['signal'],'WAIT')
    def test_missing_strike(self):
        m,c,t=fixture(self.now); m.pop('floor_strike'); self.assertEqual(bot.analyze(m,c,t,self.now)['signal'],'WAIT')
        m['yes_sub_title']='Target Price: $60,701.08'; self.assertEqual(bot.target(m),60701.08)
    def test_stale_ticker(self):
        m,c,t=fixture(self.now); t['time']=iso(self.now-40)
        with self.assertRaises(ValueError): bot.analyze(m,c,t,self.now)
    def test_gap(self):
        m,c,t=fixture(self.now); del c[-5]
        with self.assertRaises(ValueError): bot.analyze(m,c,t,self.now)
    def test_fakeout(self):
        m,c,t=fixture(self.now); c[-2][2]=c[-1][4]+1; c[-1][2]=c[-1][4]+8
        s=bot.analyze(m,c,t,self.now); self.assertEqual(s['signal'],'WAIT'); self.assertIn('fakeout',s['breakout'])
    def test_spread(self):
        m,c,t=fixture(self.now); m['yes_bid_dollars']='0.10'
        self.assertEqual(bot.analyze(m,c,t,self.now)['signal'],'WAIT')
    def test_market_select(self):
        m,c,t=fixture(self.now); future=dict(m,open_time=iso(self.now+1)); closed=dict(m,close_time=iso(self.now-1)); self.assertEqual(bot.select_market([future,closed,m],self.now),m)
    def test_paper_and_settle(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot,'DB',str(Path(d)/'test.sqlite')):
            bot.init_db(); s=bot.analyze(*fixture(self.now),self.now)
            self.assertTrue(bot.record(s)[0]); self.assertFalse(bot.record(s)[0]); self.assertEqual(bot.history()[1]['total'],1)
            with bot.connect() as c: c.execute('UPDATE paper SET close=?',(self.now-1,))
            with patch.object(bot,'get',return_value={'market':{'status':'finalized','result':'yes'}}): bot.settle()
            stats=bot.history()[1]; self.assertEqual(stats['wins'],1); self.assertAlmostEqual(stats['pnl'],.47)
    def test_http(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot,'DB',str(Path(d)/'test.sqlite')),patch.object(bot,'PASSWORD',''):
            bot.init_db(); server=bot.ThreadingHTTPServer(('127.0.0.1',0),bot.Handler); t=threading.Thread(target=server.serve_forever,daemon=True); t.start()
            url='http://127.0.0.1:'+str(server.server_port)
            try:
                with urlopen(url+'/') as r: self.assertIn(b'MANUAL SIGNALS',r.read())
                with urlopen(url+'/api/state') as r: self.assertEqual(json.load(r)['signal'],'WAIT')
                with self.assertRaises(HTTPError) as exc:
                    urlopen(Request(url+'/api/auto/on',method='POST',headers={'X-Bot-Action':'paper'}))
                self.assertEqual(exc.exception.code,404)
                with urlopen(url+'/health') as r: self.assertEqual(json.load(r)['status'],'ok')
                with urlopen(url+'/api/state') as r: self.assertNotIn('auto',json.load(r))
                with self.assertRaises(HTTPError) as exc:
                    urlopen(Request(url+'/api/record',method='POST',headers={'X-Bot-Action':'paper'}))
                self.assertEqual(exc.exception.code,409)
                with patch.object(bot,'PASSWORD','long-test-password-123'):
                    with self.assertRaises(HTTPError) as exc: urlopen(url+'/api/state')
                    self.assertEqual(exc.exception.code,401)
                    import base64
                    auth='Basic '+base64.b64encode(b'bot:long-test-password-123').decode()
                    with urlopen(Request(url+'/api/state',headers={'Authorization':auth})) as r: self.assertEqual(r.status,200)
                    with urlopen(url+'/health') as r: self.assertEqual(r.status,200)
            finally: server.shutdown(); server.server_close(); t.join()
if __name__=='__main__': unittest.main()
