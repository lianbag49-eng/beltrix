import os,json,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import yfinance as yf
import pandas as pd
import numpy as np
import requests,io,time
state={"status":"starting","results":[],"errors":[]}
def load(ticker):
 errors=[]
 try:
  d=yf.Ticker(ticker).history(start="2011-01-01",auto_adjust=True,timeout=20)
  if len(d)>0: return d,"Yahoo adjusted"
 except Exception as e: errors.append(str(e))
 try:
  response=requests.get("https://stooq.com/q/d/l/",params={"s":ticker.lower()+".us","i":"d","d1":"20110101"},timeout=25)
  response.raise_for_status()
  d=pd.read_csv(io.StringIO(response.text),parse_dates=["Date"]).set_index("Date").sort_index()
  if len(d)<30 or not {"Open","High","Low","Close"}.issubset(d.columns): raise ValueError("invalid Stooq data")
  return d,"Stooq vendor-adjusted; adjustment basis not independently verified"
 except Exception as e: errors.append(str(e))
 raise ValueError("; ".join(errors) or "no data")
def fundamentals(t,d):
 # Filing-date lag, annual original filings only; no later restatements.
 ciks={"PLTR":1321655,"META":1326801,"VST":1692819,"INTC":50863,"PYPL":1633917,"AMD":2488,"NVDA":1045810}
 if t not in ciks: raise ValueError("Unsupported foreign issuer")
 agent=os.environ.get("SEC_USER_AGENT")
 if not agent: raise ValueError("SEC_USER_AGENT contact required")
 res=requests.get("https://data.sec.gov/api/xbrl/companyfacts/CIK%010d.json"%ciks[t],headers={"User-Agent":agent},timeout=30); res.raise_for_status()
 facts=res.json()["facts"]["us-gaap"]
 def annual(tags,unit):
  rows=[]
  for tag in tags:
   for x in facts.get(tag,{}).get("units",{}).get(unit,[]):
    if x.get("form")!="10-K" or not x.get("filed"): continue
    if "start" in x and not 330<=(pd.Timestamp(x["end"])-pd.Timestamp(x["start"])).days<=400: continue
    rows.append((x["end"],x["filed"],x["val"]))
  if not rows: return pd.Series(np.nan,index=d.index)
  z=pd.DataFrame(rows,columns=["end","filed","val"]).sort_values("filed").drop_duplicates("end",keep="first")
  z=z.sort_values("filed").drop_duplicates("filed",keep="last")
  s=pd.Series(z.val.values,index=pd.to_datetime(z.filed)+pd.Timedelta(days=1))
  return s.reindex(d.index.union(s.index)).sort_index().ffill().reindex(d.index)
 rev=annual(["RevenueFromContractWithCustomerExcludingAssessedTax","Revenues","SalesRevenueNet"],"USD")
 ni=annual(["NetIncomeLoss"],"USD")
 ocf=annual(["NetCashProvidedByUsedInOperatingActivities"],"USD")
 capex=annual(["PaymentsToAcquirePropertyPlantAndEquipment"],"USD")
 assets=annual(["Assets"],"USD"); liabilities=annual(["Liabilities"],"USD")
 # Accounting-only quality proxy: no split-inconsistent price/share ratios.
 fcf=ocf-capex
 valid=rev.notna()&ni.notna()&fcf.notna()&assets.notna()&liabilities.notna()&(assets>0)&(rev>0)
 mask=valid&(ni>0)&(fcf>0)&(liabilities/assets<.8)
 return mask,{"valid_days":int(valid.sum()),"pass_days":int(mask.sum()),"method":"Annual original 10-K, available day after filing; quality proxy only, not valuation"}

def wilder_rsi(c, n=14):
 delta=c.diff()
 gains=delta.clip(lower=0)
 losses=-delta.clip(upper=0)
 def smooth(x):
  seed=x.rolling(n,min_periods=n).mean()
  first=seed.first_valid_index()
  if first is None: return seed
  z=x.loc[first:].copy()
  z.iloc[0]=seed.loc[first]
  return z.ewm(alpha=1/n,adjust=False).mean().reindex(c.index)
 g,l=smooth(gains),smooth(losses)
 r=100-100/(1+g/l)
 return r.mask((g==0)&(l==0),50).mask((g>0)&(l==0),100)

def portfolio(frames, windows=None, choices=None, schedule=None, valuation=None):
 close=pd.DataFrame({t:d.Close for t,d in frames.items()}).sort_index()
 opens=pd.DataFrame({t:d.Open for t,d in frames.items()}).reindex(close.index)
 signals={}
 for t,d in frames.items():
  c=d.Close; r=wilder_rsi(c); dd=c/c.rolling(252).max()-1
  # Confirmed swing-high supply zone: pivot known only two sessions later.
  pivot=(d.High==d.High.rolling(5,center=True).max())
  upper=d.High.where(pivot).shift(2).ffill(limit=60)
  lower=pd.concat([d.Open,c],axis=1).max(axis=1).where(pivot).shift(2).ffill(limit=60)
  breakout=(c>upper)&(c.shift(1)<=upper)&(upper==upper.shift(1))
  zone=upper.where(breakout).ffill(limit=20)
  floor=lower.where(breakout).ffill(limit=20)
  # Invalidate on a close below the supply zone; require a subsequent retest.
  invalid=(c<floor).groupby(breakout.cumsum()).cummax()
  retest=(d.Low<=zone)&(d.High>=floor)&(c>=zone)&~breakout&~invalid
  signals[t]=(r,dd,retest)
 out=[]
 for start,end in (windows or [('2016','2020'),('2021','2023'),('2024','2026'),('2016','2026')]):
  dates=close.loc[start:end].index
  if len(dates)<2: continue
  for threshold in [25,30,35,40]:
   for mitigation in [False,True]:
    if choices is not None and (threshold,mitigation) not in choices: continue
    if schedule is not None and (threshold,mitigation)!=(40,True): continue
    cash=100000.; holdings={}; equity=[]; trades=0
    masks={}
    for t,(r,dd,rt) in signals.items():
     m=(r<=threshold)&(dd<=-.3)
     if mitigation: m=m.rolling(60,min_periods=1).max().astype(bool)&rt
     if valuation is not None:
      m=m & valuation.get(t,pd.Series(False,index=m.index)).reindex(m.index,fill_value=False)
     masks[t]=(m&~m.shift(1,fill_value=False)).reindex(close.index,fill_value=False).shift(1,fill_value=False)
    if schedule is not None:
     for t,(r,dd,rt) in signals.items():
      combined=pd.Series(False,index=close.index)
      for year,(rr,mm) in schedule.items():
       m=(r<=rr)&(dd<=-.3)
       if mm: m=m.rolling(60,min_periods=1).max().astype(bool)&rt
       if valuation is not None: m=m & valuation.get(t,pd.Series(False,index=m.index)).reindex(m.index,fill_value=False)
       entry=(m&~m.shift(1,fill_value=False)).reindex(close.index,fill_value=False).shift(1,fill_value=False)
       combined |= entry & (close.index.year==year)
      masks[t]=combined
    marks=close.ffill()
    for i,dt in enumerate(dates):
     for t,(qty,j) in list(holdings.items()):
      p=opens.at[dt,t]
      if i-j>=252 and pd.notna(p) and p>0:
       cash+=qty*p*.999; del holdings[t]
     nav=cash+sum(q*(opens.at[dt,t] if pd.notna(opens.at[dt,t]) else marks.shift(1).at[dt,t]) for t,(q,j) in holdings.items())
     for t in sorted(frames):
      p=opens.at[dt,t]
      if t not in holdings and masks[t].at[dt] and pd.notna(p) and p>0:
       budget=min(cash,nav*.1)
       if budget>1: holdings[t]=(budget/(p*1.001),i); cash-=budget; trades+=1
     equity.append(cash+sum(q*marks.at[dt,t] for t,(q,j) in holdings.items()))
    e=pd.Series(equity,index=dates); dr=e.pct_change(); dr.iloc[0]=e.iloc[0]/100000-1; years=(dates[-1]-dates[0]).days/365.25
    row=dict(start=start,end=end,rsi=threshold,mitigation=mitigation,trades=trades,cagr=float((e.iloc[-1]/100000)**(1/years)-1),mdd=float((e/e.cummax().clip(lower=100000)-1).min()),sharpe=float(dr.mean()/dr.std()*np.sqrt(252)) if dr.std()>0 else None)
    out.append(row); print("DVPS portfolio",json.dumps(row),flush=True)
 return out

def walkforward(frames, valuation=None):
 folds=[]
 for year in range(2016,2027):
  train=portfolio(frames,[(str(year-3),str(year-1))],valuation=valuation)
  eligible=[r for r in train if r["trades"]>=3 and r["sharpe"] is not None]
  if not eligible:
   folds.append({"year":year,"status":"insufficient training trades"}); continue
  best=max(eligible,key=lambda r:r["sharpe"])
  test=portfolio(frames,[(str(year),str(year))],[(best["rsi"],best["mitigation"])],valuation=valuation)
  if test: folds.append({"year":year,"train":best,"test":test[0]})
 schedule={x["year"]:(x["train"]["rsi"],x["train"]["mitigation"]) for x in folds if "train" in x}
 continuous=portfolio(frames,[("2016","2025")],schedule=schedule,valuation=valuation) if schedule else []
 return {"continuous":continuous,"schedule":schedule,"folds":folds,"limitations":"Independent folds reset cash; continuous field carries holdings. Ten-year target 2016-2025; check coverage and missing folds. Retrospective universe."}

def run():
 state["status"]="running"
 frames={}
 benchmarks={}
 for ticker in ["PLTR","META","VST","GRAB","INTC","PYPL","AMD","NVDA","QQQ","SPY"]:
  try:
   d,source=load(ticker)
   d.index=pd.DatetimeIndex(d.index).tz_localize(None).normalize()
   if ticker not in ["SPY","QQQ"]: frames[ticker]=d
   else: benchmarks[ticker]=d
   state.setdefault("sources",{})[ticker]=source
   c=d.Close; rsi=wilder_rsi(c); dd=c/c.rolling(252,min_periods=252).max()-1
   for drop in [.2,.3,.4,.5,.6]:
    for r in [25,30,35,40]:
     for h in [63,126,252,504,756,1260]:
      mask=(dd<=-drop)&(rsi<=r); entries=mask&~mask.shift(1,fill_value=False)
      returns=c.shift(-h-1)/d.Open.shift(-1)*.999/1.001-1
      v=returns[entries].dropna()
      if len(v): state["results"].append({"ticker":ticker,"drop":drop,"rsi":r,"days":h,"n":len(v),"mean":float(v.mean()),"win":float((v>0).mean())})
   state.setdefault("coverage",{})[ticker]=len(d)
   print("DVPS coverage",ticker,len(d),source,flush=True)
  except Exception as e:
   state["errors"].append({"ticker":ticker,"error":str(e)})
   print("DVPS error",ticker,str(e),flush=True)
 try:
  state["portfolio"]=portfolio(frames) if frames else []
 except Exception as e: state["errors"].append({"portfolio":str(e)})
 try:
  state["walkforward"]=walkforward(frames)
  quality={}; state["fundamental_coverage"]={}
  for t,d in frames.items():
   try:
    quality[t],state["fundamental_coverage"][t]=fundamentals(t,d)
   except Exception as e: state["fundamental_coverage"][t]={"error":str(e)}
  if any(m.any() for m in quality.values()):
   state["quality_walkforward"]=walkforward(frames,valuation=quality)
   state["quality_oos"]=state["quality_walkforward"]["continuous"]
  print("DVPS fundamental coverage",json.dumps(state["fundamental_coverage"]),flush=True)
  print("DVPS quality OOS",json.dumps(state.get("quality_oos",[])),flush=True)
  state["benchmarks"]={}
  for t,d in benchmarks.items():
   e=d.Close.loc["2016":"2025"].dropna(); dr=e.pct_change().dropna()
   if len(e)>1: state["benchmarks"][t]={"cagr":float((e.iloc[-1]/e.iloc[0])**(365.25/(e.index[-1]-e.index[0]).days)-1),"mdd":float((e/e.cummax()-1).min()),"sharpe":float(dr.mean()/dr.std()*np.sqrt(252)) if dr.std()>0 else None}
  print("DVPS benchmarks",json.dumps(state["benchmarks"]),flush=True)
  print("DVPS walkforward",json.dumps(state["walkforward"]),flush=True)
 except Exception as e: state["errors"].append({"walkforward":str(e)})
 state["status"]="complete" if state["results"] else "failed"
 print("DVPS summary",state["status"],len(state["results"]),state.get("coverage",{}),flush=True)
class Handler(BaseHTTPRequestHandler):
 def do_HEAD(self):
  self.send_response(200); self.end_headers()
 def do_GET(self):
  b=json.dumps(state).encode(); self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(b)
threading.Thread(target=run,daemon=True).start()
ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT",10000))),Handler).serve_forever()
