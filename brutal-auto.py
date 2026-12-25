#!/usr/bin/env python3
# Brutal Auto V4: smooth time-of-day prior + saturated-traffic feedback. MIT-style template, sanitized.
import subprocess, re, datetime, json, os, time, ipaddress, sys
# ===== CONFIG: edit for your VPS =====
PROXY_PORTS=(8445,8443)      # your proxy inbound ports (add test-file port if used)
TZ_OFFSET_HOURS=8            # client timezone offset from UTC
RATE_MIN, RATE_MAX = 15, 90  # Mbps; RATE_MAX = your measured sweet spot
GAIN=20                      # cwnd_gain, 20 = 2.0x BDP (25 tested: no gain)
# Time-of-day prior anchors (hour, Mbps) from ladder tests; re-measure yours.
PRIOR_ANCHORS=[(0,80),(1,87),(2,90),(6.5,90),(7.5,70),(8.5,45),(9.5,35),(16,35),(17,25),(22,25),(23,60),(24,80)]
DECISION_WINDOW_SEC=1800     # 30 min; shorter felt laggy in practice
STATE='/var/lib/brutal-v3.json'; LOG='/var/log/brutal-v3.log'; MINLOG='/var/log/brutal-v3-minutes.log'
def load():
    try: return json.load(open(STATE))
    except Exception: return {}
def save(d):
    t=STATE+'.tmp'; json.dump(d,open(t,'w')); os.replace(t,STATE)
def base_rate():
    h=datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=TZ_OFFSET_HOURS))).hour
    return 90 if 1<=h<7 else 80 if h>=23 or h<1 else 35 if h<17 else 25
def clip(x,lo,hi): return max(lo,min(hi,x))
def prior_rate(ts):
    dt=datetime.datetime.fromtimestamp(ts,datetime.timezone(datetime.timedelta(hours=TZ_OFFSET_HOURS)))
    h=dt.hour+dt.minute/60+dt.second/3600
    anchors=PRIOR_ANCHORS
    for (t0,c0),(t1,c1) in zip(anchors,anchors[1:]):
        if t0<=h<=t1:
            x=clip((h-t0)/(t1-t0),0,1); return c0+(c1-c0)*(3*x*x-2*x*x*x)
    return 80
out=subprocess.run(['ss','-tin','state','established'],capture_output=True,text=True).stdout
conns={}; ips=set(); locals_=set()
lines=out.splitlines()
for i,line in enumerate(lines):
    m=re.search(r'(\S+):('+'|'.join(map(str,PROXY_PORTS))+r')\s+(\S+):(\d+)\s*$',line)
    if not m: continue
    local=m.group(1).strip('[]'); peer=m.group(3).strip('[]'); pport=m.group(4)
    if local.startswith('::ffff:'): local=local[7:]
    if peer.startswith('::ffff:'): peer=peer[7:]
    locals_.add(local)
    try:
        ip=ipaddress.ip_address(peer)
        if ip.is_private or ip.is_loopback or ip.is_link_local: continue
    except Exception: continue
    if peer in locals_: continue
    ips.add(peer)
    d=lines[i+1] if i+1<len(lines) else ''
    def g(k):
        x=re.search(k+r':(\d+)',d); return int(x.group(1)) if x else 0
    r=re.search(r'rtt:([0-9.]+)/',d)
    conns[f"{m.group(2)}-{peer}-{pport}"]={'sent':g('bytes_sent'),'retrans':g('bytes_retrans'),'acked':g('bytes_acked'),'rtt':float(r.group(1)) if r else 0}
st=load(); now=time.time()
# 迁移v2 rate
if not st:
    try: st={'rate':json.load(open('/var/lib/brutal-v2.json')).get('rate')}
    except Exception: st={}
rate=st.get('rate') or base_rate()

if '--probe-only' in sys.argv:
    cur=subprocess.run(['brutalctl','list'],capture_output=True,text=True).stdout
    have={}
    for line in cur.splitlines()[1:]:
        m=re.match(r'(\S+?)/(32|128)\s+([0-9.]+)',line)
        if m: have[m.group(1)]=float(m.group(3))
    added=0
    for ip in ips:
        if have.get(ip)!=rate:
            pref=f"{ip}/128" if ':' in ip else f"{ip}/32"
            subprocess.run(['brutalctl','add',pref,str(rate),f'gain={GAIN}'],check=False); added+=1
    print(f"probe rate={rate} ips={len(ips)} added={added}")
    sys.exit(0)
prev=st.get('conns',{}); ds=dr=da=0; rtt_w=0; rtt_max=0
for k,c in conns.items():
    if k in prev and c['sent']>=prev[k]['sent']:
        dda=max(0,c['acked']-prev[k]['acked'])
        ds+=c['sent']-prev[k]['sent']; dr+=c['retrans']-prev[k]['retrans']; da+=dda; rtt_w+=c['rtt']*dda; rtt_max=max(rtt_max,c['rtt'])
last=st.get('last_ts',now); dur=max(1.0,min(300.0,now-last)) if st else 60.0
minute={'t':now,'dur':dur,'ds':ds,'dr':dr,'da':da,'rtt_w':rtt_w,'rtt_max':rtt_max}
window=st.get('window',[]); window.append(minute)
with open(MINLOG,'a') as f: f.write(json.dumps(minute)+'\n')
since=st.get('since',now); cooldown=st.get('cooldown',0); shadow_fields={k:st[k] for k in ('shadow_rate','shadow_stable','shadow_down','shadow_cooldown') if k in st}; v4_fields={k:st[k] for k in ('v4_stable','v4_down') if k in st}
if now-since>=DECISION_WINDOW_SEC:
    active=[m for m in window if m['ds']*8/m['dur']/1e6>=0.3*rate]
    asec=sum(m['dur'] for m in active); ads=sum(m['ds'] for m in active); adr=sum(m['dr'] for m in active); ada=sum(m['da'] for m in active)
    offered=ads*8/asec/1e6 if asec else 0; delivered=ada*8/asec/1e6 if asec else 0
    p=adr/ads if ads else 0; rtt=(sum(m['rtt_w'] for m in active)/ada) if ada else 0
    rmax=max([m['rtt_max'] for m in active],default=0)
    old=rate; decision='hold'; reason=''
    prior=prior_rate(now)
    sat=[m for m in window if m['ds']*8/m['dur']/1e6>=0.8*old]
    sat_sec=sum(m['dur'] for m in sat); sds=sum(m['ds'] for m in sat); sdr=sum(m['dr'] for m in sat); sda=sum(m['da'] for m in sat)
    sp=sdr/sds if sds else 0; srtt=(sum(m['rtt_w'] for m in sat)/sda) if sda else 0; sq=max(0,srtt-90)
    su=(sda*8/sat_sec/1e6/old) if sat_sec else 0
    v4_stable=st.get('v4_stable',0); v4_down=st.get('v4_down',0)
    if sat_sec<120:
        target=round(clip(prior,RATE_MIN,RATE_MAX))
        if asec<120:
            rate=target; decision='v4_idle_prior'
        else:
            rate=round(clip(old+clip(target-old,-10,10),RATE_MIN,RATE_MAX)); decision='v4_censored_prior'
        reason=f'prior={prior:.1f} sat_sec={sat_sec:.0f} active_sec={asec:.0f}'
        v4_stable=0; v4_down=0
    else:
        L=clip((sp-0.08)/0.10,0,1); Q=clip((sq-160)/200,0,1)
        H=clip((su-0.85)/0.10,0,1); G=clip((0.14-sp)/0.08,0,1)*clip((260-sq)/120,0,1)
        delta_pct=0.04*H*G-0.08*L-0.06*Q
        severe=(sp>=0.20 or sq>=360)
        if severe:
            rate=round(clip(old-min(12,max(3,old*(0.08*L+0.06*Q))),15,90)); decision='v4_emergency_down'; cooldown=1; v4_stable=0; v4_down=0
        elif delta_pct>0.005 and cooldown<=0:
            v4_stable+=1; v4_down=0
            if v4_stable<2: decision='v4_wait_stable'
            else: rate=round(clip(old+min(4,old*delta_pct),15,min(90,prior+8))); decision='v4_up'; v4_stable=0
        elif delta_pct<-0.01:
            v4_down+=1; v4_stable=0
            if v4_down<2: decision='v4_wait_down'
            else: rate=round(clip(old+max(-12,old*delta_pct),15,90)); decision='v4_down'; v4_down=0; cooldown=1
        else:
            decision='v4_hold'; v4_stable=0; v4_down=0
        if cooldown>0 and not severe: cooldown-=1
        cap=min(90,prior+8)
        if rate>cap: rate=max(round(cap),rate-5); decision+='_prior_cap'
        reason=f'prior={prior:.1f} sat_sec={sat_sec:.0f} p={sp:.3f} rtt={srtt:.0f} q={sq:.0f} u={su:.2f} delta={delta_pct:.3f}'
    v4_fields={'v4_stable':v4_stable,'v4_down':v4_down}
    # V4 shadow only: smooth prior + calibrated feedback; never changes actual rate
    shadow_rate=st.get('shadow_rate') or old
    shadow_stable=st.get('shadow_stable',0); shadow_down=st.get('shadow_down',0); shadow_cooldown=st.get('shadow_cooldown',0)
    prior=prior_rate(now)
    sat=[m for m in window if m['ds']*8/m['dur']/1e6>=0.8*old]
    sat_sec=sum(m['dur'] for m in sat); sds=sum(m['ds'] for m in sat); sdr=sum(m['dr'] for m in sat); sda=sum(m['da'] for m in sat)
    sp=sdr/sds if sds else 0; srtt=(sum(m['rtt_w'] for m in sat)/sda) if sda else 0; sq=max(0,srtt-90)
    su=(sda*8/sat_sec/1e6/old) if sat_sec else 0
    if sat_sec<120:
        shadow_new=round(clip(prior,RATE_MIN,RATE_MAX)); shadow_decision='idle_prior'; shadow_stable=0; shadow_down=0
    else:
        L=clip((sp-0.08)/0.10,0,1); Q=clip((sq-160)/200,0,1)
        H=clip((su-0.85)/0.10,0,1); G=clip((0.14-sp)/0.08,0,1)*clip((260-sq)/120,0,1)
        delta_pct=0.04*H*G-0.08*L-0.06*Q
        severe=(sp>=0.20 or sq>=360)
        if severe:
            shadow_new=round(clip(shadow_rate-min(12,max(3,shadow_rate*(0.08*L+0.06*Q))),15,90)); shadow_decision='emergency_down'; shadow_cooldown=1; shadow_stable=0; shadow_down=0
        elif delta_pct>0.005 and shadow_cooldown<=0:
            shadow_stable+=1; shadow_down=0
            if shadow_stable<2: shadow_new=shadow_rate; shadow_decision='wait_stable'
            else: shadow_new=round(clip(shadow_rate+min(4,shadow_rate*delta_pct),15,min(90,prior+8))); shadow_decision='up'; shadow_stable=0
        elif delta_pct<-0.01:
            shadow_down+=1; shadow_stable=0
            if shadow_down<2: shadow_new=shadow_rate; shadow_decision='wait_down'
            else: shadow_new=round(clip(shadow_rate+max(-12,shadow_rate*delta_pct),15,90)); shadow_decision='down'; shadow_down=0; shadow_cooldown=1
        else:
            shadow_new=shadow_rate; shadow_decision='hold'; shadow_stable=0; shadow_down=0
        if shadow_cooldown>0 and not severe: shadow_cooldown-=1
        cap=min(90,prior+8)
        if shadow_new>cap: shadow_new=max(round(cap),shadow_new-5); shadow_decision+='_prior_cap'
    shadow_fields={'shadow_rate':shadow_new,'shadow_stable':shadow_stable,'shadow_down':shadow_down,'shadow_cooldown':shadow_cooldown}
    with open('/var/log/brutal-v4-shadow.log','a') as f:
        f.write(json.dumps({'t':now,'actual_old':old,'actual_new':rate,'shadow_old':shadow_rate,'shadow_new':shadow_new,'prior':round(prior,1),'decision':shadow_decision,'sat_sec':round(sat_sec),'p':round(sp,4),'rtt':round(srtt),'q':round(sq),'u':round(su,3)})+'\n')
    with open(LOG,'a') as f:
        f.write(f"{datetime.datetime.now()} old={old} new={rate} decision={decision} reason={reason} window_sec={now-since:.0f} active_sec={asec:.0f} sent={ads} retrans={adr} acked={ada} p={p:.3f} rtt={rtt:.0f} rtt_max={rmax:.0f} offered={offered:.2f}Mbps delivered_active={delivered:.2f}Mbps ips={len(ips)}\n")
    window=[]; since=now
cur=subprocess.run(['brutalctl','list'],capture_output=True,text=True).stdout
have={}
for line in cur.splitlines()[1:]:
    m=re.match(r'(\S+?)/(32|128)\s+([0-9.]+)',line)
    if m: have[m.group(1)]=float(m.group(3))
seen=st.get('seen',{})
for ip in ips:
    seen[ip]=now
    if have.get(ip)!=rate:
        pref=f"{ip}/128" if ':' in ip else f"{ip}/32"
        subprocess.run(['brutalctl','add',pref,str(rate),f'gain={GAIN}'],check=False)
for ip in list(have):
    if ip not in ips and now-seen.get(ip,0)>86400:
        pref=f"{ip}/128" if ':' in ip else f"{ip}/32"
        subprocess.run(['brutalctl','del',pref],check=False); seen.pop(ip,None)
        with open(LOG,'a') as f: f.write(f"{datetime.datetime.now()} cleanup stale rule family={'v6' if ':' in ip else 'v4'}\n")
save({'rate':rate,'conns':conns,'window':window,'since':since,'seen':seen,'last_ts':now,'cooldown':cooldown,**shadow_fields,**v4_fields})
json.dump({'rate':rate,'ts':now},open('/var/lib/brutal-rate.json','w'))
print(f"rate={rate} ips={len(ips)}")
