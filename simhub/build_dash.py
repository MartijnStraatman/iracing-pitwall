"""Builds "RDP-X Fuel and Standings.simhubdash" next to this file: python simhub/build_dash.py

A SimHub dashboard (800x480, iRacing) is JSON in a zip; see README.md here for what it shows.
"""
import json,uuid,zipfile
from pathlib import Path
HERE=Path(__file__).resolve().parent
NAME="RDP-X Fuel and Standings"; W,H=800,480
NS="SimHub.Plugins.OutputPlugins.GraphicalDash.Models."
uid=lambda s:str(uuid.uuid5(uuid.NAMESPACE_URL,"rdpx-"+s))
RAW="DataCorePlugin.GameRawData.Telemetry."; G="DataCorePlugin.GameData."
v=lambda n:f"[variable.{n}]"
V=[]
def var(n,e): V.append({"VariableName":n,"EvaluateOnlyOnce":False,"OverrideWithParentDashboardVariableWhenAvailable":True,"ValueExpression":{"Expression":e},"EvaluateBeforeScreenRoles":False})
num=lambda n,d="0.0":f"isnull({v(n)},{d})"
# ---- live readings
var("Fuel",f"isnull([{RAW}FuelLevel],0.0)")
var("Lap",f"isnull([{RAW}LapCompleted],-1)")
var("Clock",f"isnull([{RAW}SessionTime],0.0)")
var("SessKey",f"isnull([{RAW}SessionUniqueID],0)*100.0+isnull([{RAW}SessionNum],0)")
var("Live",f"if(isnull([{RAW}IsOnTrack],false),if({v('Fuel')}>0,1,0),0)")
var("Pit",f"if(isnull([{RAW}OnPitRoad],false),1,0)")
var("Caution",f"if(isnull([{RAW}SessionFlagsDetails.Iscaution],false),1,if(isnull([{RAW}SessionFlagsDetails.IscautionWaving],false),1,0))")
# ---- lap bookkeeping (variables further down still hold last frame's value)
var("Reset",f"if({v('SessKey')}={num('PrevKey','-1.0')},0,1)")
var("Cross",f"if({v('Lap')}={num('PrevLap','-99')},0,1)")
var("Used",f"{num('StartFuel')}-{v('Fuel')}")
var("Took",f"{v('Clock')}-{num('StartClock')}")
var("Good",f"if({v('Reset')}=0 && {v('Cross')}=1 && {v('Lap')}={num('PrevLap','-99')}+1 && {num('Clean','0')}=1 && {v('Live')}=1 && {v('Pit')}=0 && {v('Used')}>0.05 && {v('Took')}>10,1,0)")
for p,src in(("F","Used"),("T","Took")):
    for i in range(5,0,-1):
        new=v(src) if i==1 else num(f"{p}{i-1}")
        var(f"{p}{i}",f"if({v('Reset')}=1,0.0,if({v('Good')}=1,{new},{num(f'{p}{i}')}))")
var("Clean",f"if({v('Reset')}=1,0,if({v('Live')}=1 && {v('Pit')}=0 && {v('Caution')}=0 && {v('Fuel')}<={num('PrevFuel')}+0.2,if({v('Cross')}=1,1,{num('Clean','0')}),0))")
var("StartFuel",f"if({v('Reset')}=1 || {v('Cross')}=1,{v('Fuel')},{num('StartFuel')})")
var("StartClock",f"if({v('Reset')}=1 || {v('Cross')}=1,{v('Clock')},{num('StartClock')})")
var("PrevLap",v("Lap")); var("PrevKey",v("SessKey")); var("PrevFuel",v("Fuel"))
# ---- results
var("Laps","+".join(f"if({v(f'F{i}')}>0,1,0)" for i in range(1,6)))
var("Avg",f"if({v('Laps')}>0,({'+'.join(v(f'F{i}') for i in range(1,6))})/{v('Laps')},0.0)")
var("LapTime",f"if({v('Laps')}>0,({'+'.join(v(f'T{i}') for i in range(1,6))})/{v('Laps')},0.0)")
var("PerLap",f"if({v('Avg')}>0,{v('Avg')},isnull([DataCorePlugin.Computed.Fuel_LitersPerLap],0.0))")
var("FuelLaps",f"if({v('PerLap')}>0,{v('Fuel')}/{v('PerLap')},0.0)")
var("FuelTime",f"if({v('Live')}=0,0.0,if({v('LapTime')}>0,{v('FuelLaps')}*{v('LapTime')},isnull(timespantoseconds([DataCorePlugin.Computed.Fuel_RemainingTime]),0.0)))")
var("RaceLeft",f"isnull(timespantoseconds([{G}SessionTimeLeft]),0.0)")
var("Timed",f"if({v('RaceLeft')}>0 && {v('RaceLeft')}<=90000,1,0)")
var("IsRace",f"if(isnull([{G}SessionTypeName],'')='Race',1,0)")
# the race ends when the leader comes round after the clock, ours when we do after that: up to a lap each
var("ToFlag",f"if({v('LapTime')}>0 && {v('IsRace')}=1 && {v('Timed')}=1 && {v('FuelTime')}>{v('RaceLeft')}+2*{v('LapTime')},1,0)")
# ---- standings window: class top 3, then 7 cars around the player
var("Me","isnull(getplayerleaderboardposition(),-1)")
var("MyClassPos",f"if({v('Me')}>0,isnull(driverclassposition({v('Me')}),0),0)")
var("Cars",f"if({v('MyClassPos')}>0,isnull([{G}PlayerClassOpponentsCount],0),isnull([{G}OpponentsCount],0))")
var("From",f"if({v('Cars')}<=10 || {v('MyClassPos')}<=7,4,if({v('MyClassPos')}-3>{v('Cars')}-6,{v('Cars')}-6,{v('MyClassPos')}-3))")
for k in range(1,11):
    idx=str(k) if k<=3 else f"{v('From')}+{k-4}"
    var(f"P{k}",f"if({idx}>{v('Cars')},0,if({v('MyClassPos')}>0,isnull(getopponentleaderboardposition_playerclassonly({idx}),0),{idx}))")

hms=lambda s:f"format(truncate({s}/3600),'0')+':'+format(truncate({s}/60)%60,'00')+':'+format(truncate({s})%60,'00')"
FONT="Segoe UI"; GREY="#FF9AA7B4"; WHITE="#FFFFFFFF"; PANEL="#FF161C23"; GREEN="#FF3DDC84"
# the team's orange, as the dashboard's --accent: our own row and edges, with dark text on it; never a number or a warning
ORANGE="#FFF73B00"; INK="#FF120700"
YELLOW="#FFF2C230"; RED="#FFFF6257"      # warnings, as the dashboard's --warn and --bad
def base(t,name,x,y,w,h,**k):
    return {"$type":NS+t+", SimHub.Plugins",**k,"Height":float(h),"Left":float(x),"Top":float(y),"Visible":True,"Width":float(w),"Name":name}
def bind(**b): return {k:{"Formula":{"Expression":e},"Mode":2} for k,e in b.items()}
def text(name,x,y,w,h,s,size,color=WHITE,al=0,weight="Bold",**b):
    o=base("TextItem",name,x,y,w,h,IsTextItem=True,Font=FONT,FontWeight=weight,FontSize=float(size),Text=s,TextColor=color,HorizontalAlignment=al,VerticalAlignment=1,BackgroundColor="#00FFFFFF")
    if b:o["Bindings"]=bind(**b)
    return o
def rect(name,x,y,w,h,c,r=0,edge=None,**b):
    o=base("RectangleItem",name,x,y,w,h,IsRectangleItem=True,BackgroundColor=c)
    if r:o["BorderStyle"]={f"Radius{a}":r for a in("TopLeft","TopRight","BottomLeft","BottomRight")}
    if edge:o["BorderStyle"]={"BorderColor":edge,"BorderTop":4,"RadiusBottomLeft":r,"RadiusBottomRight":r}
    if b:o["Bindings"]=bind(**b)
    return o
A=[]
def panel(n,x,y,w,h,label,edge=None): A.extend([rect(n+" panel",x,y,w,h,PANEL,8,edge),text(n+" label",x+16,y+8,w-32,34,label,24,GREY,0,"SemiBold")])
panel("Fuel",6,6,390,250,"FUEL  (L)",ORANGE)
A.append(text("Fuel",12,44,378,150,"62.4",130,al=1,Text=f"if({v('Fuel')}>0,format({v('Fuel')},'0.0'),'--')",
  TextColor=f"if({v('Live')}=0 || {v('PerLap')}<=0,'{WHITE}',if({v('FuelLaps')}<2,'{RED}',if({v('FuelLaps')}<4,'{YELLOW}','{WHITE}')))"))
A.append(text("Fuel laps",12,200,378,44,"21.7 laps",32,GREY,1,"SemiBold",Text=f"if({v('Live')}=1 && {v('FuelLaps')}>0,format({v('FuelLaps')},'0.0')+' laps','')"))
panel("Fuel time",404,6,390,250,"FUEL TIME",ORANGE)
A.append(text("Fuel time",408,44,382,150,"0:39:12",100,al=1,Text=f"if({v('FuelTime')}>0,{hms(v('FuelTime'))},'--')",
  TextColor=f"if({v('ToFlag')}=1,'{GREEN}','{WHITE}')"))
A.append(text("Fuel time note",408,200,382,44,"",28,GREEN,1,"SemiBold",Text=f"if({v('ToFlag')}=1,'to the finish','')"))
panel("Last lap",6,264,258,210,"LAST LAP  (L)")
A.append(text("Last lap",10,302,250,110,"2.91",80,al=1,Text=f"if({v('F1')}>0,format({v('F1')},'0.00'),'--')"))
panel("Average",271,264,258,210,"AVG 5 LAPS  (L)")
A.append(text("Average",275,302,250,110,"2.87",80,al=1,Text=f"if({v('Avg')}>0,format({v('Avg')},'0.00'),'--')"))
A.append(text("Average count",275,420,250,40,"",24,GREY,1,"SemiBold",Text=f"if({v('Laps')}<5,format({v('Laps')},'0')+' of 5 laps','')"))
panel("Race left",536,264,258,210,"RACE LEFT")
A[-1]["Bindings"]=bind(Text=f"if({v('IsRace')}=1,'RACE LEFT','SESSION LEFT')")
left=f"isnull([{G}RemainingLaps],0)"
A.append(text("Race left",538,302,254,110,"1:23:45",60,WHITE,1,Text=f"if({v('Timed')}=1,{hms(v('RaceLeft'))},if({left}>0 && {left}<5000,format({left},'0')+' laps','--'))"))

B=[rect("Header",0,0,W,42,PANEL),
 text("Header position",12,0,460,42,"P9 / 24",26,WHITE,0,Text=f"if({v('MyClassPos')}>0,'P'+format({v('MyClassPos')},'0')+' / '+format({v('Cars')},'0')+'   '+isnull(drivercarclass({v('Me')}),''),'STANDINGS')"),
 text("Header lap",480,0,164,42,"LAST LAP",22,GREY,2,"SemiBold",Text=f"if({v('IsRace')}=1,'LAST LAP','BEST LAP')"),
 text("Header gap",650,0,138,42,"GAP",22,GREY,2,"SemiBold")]
RH=43.4
hp=lambda p:f"isnull(drivercurrentlaphighprecision({p}),0.0)"
gp=lambda p:f"isnull(drivergaptoleader({p}),0.0)"
pos=lambda p:f"isnull(driverposition({p}),0)"      # 0 on the grid: SimHub's gaps mean nothing yet
bl=lambda p:f"isnull(timespantoseconds(driverbestlap({p})),0.0)"
ll=lambda p:f"isnull(timespantoseconds(driverlastlap({p})),0.0)"
for k in range(1,11):
    p=v(f"P{k}"); L=v("P1"); y=round(44+(k-1)*RH,1); c=[]
    me=f"{p}={v('Me')}"; col=f"if({me},'{INK}','{WHITE}')"; h=RH-2; bg="#FF10151A" if k%2 else "#FF1A212A"
    sp=k if k<=3 else k+2; mine=k==7; tc=INK if mine else WHITE
    c.append(rect(f"Row {k}",0,y,W,h,ORANGE if mine else bg,BackgroundColor=f"if({me},'{ORANGE}','{bg}')"))
    c.append(text(f"Position {k}",4,y,54,h,str(sp),30,tc,1,Text=f"format(if({v('MyClassPos')}>0,driverclassposition({p}),driverposition({p})),'0')",TextColor=col))
    c.append(text(f"Number {k}",62,y,84,h,"#10" if mine else f"#{(k*37)%90+11}",26,INK if mine else GREY,0,"SemiBold",Text=f"'#'+isnull(drivercarnumber({p}),'')",TextColor=f"if({me},'{INK}','{GREY}')"))
    c.append(text(f"Driver {k}",150,y,330,h,"Jim" if mine else f"D. Driver {sp}",29,tc,weight="SemiBold",Text=f"isnull(drivershortname({p}),isnull(drivername({p}),''))",TextColor=col))
    lap=lambda f,s:f"if({s}>0,toshorttime({f}({p}),3,false,true),'')"
    pit=f"isnull(driveriscarinpitlane({p}),false)"
    c.append(text(f"Lap {k}",484,y,160,h,f"1:48.{k*83+101}",27,tc,2,weight="SemiBold",Text=f"if({pit},'PIT',if({v('IsRace')}=1,{lap('driverlastlap',ll(p))},{lap('driverbestlap',bl(p))}))",TextColor=f"if({me},'{INK}',if({pit},'{YELLOW}','{WHITE}'))"))
    race=f"if({pos(p)}<=0 || {pos(L)}<=0,'',if({hp(L)}-{hp(p)}>=1,'+'+format(truncate({hp(L)}-{hp(p)}),'0')+'L',if(isnull(drivergaptoleader({p})),'',format({gp(p)}-{gp(L)},'0.0',true))))"
    qual=f"if({bl(p)}>0 && {bl(L)}>0,format({bl(p)}-{bl(L)},'0.000',true),'')"
    c.append(text(f"Gap {k}",650,y,138,h,"Leader" if k==1 else f"+{sp*6.3:.1f}",27,tc,2,Text=f"if({p}={L},'Leader',if({v('IsRace')}=1,{race},{qual}))",TextColor=col))
    B.append({"$type":NS+"Layer, SimHub.Plugins","Group":False,"Repetitions":0,"Childrens":c,"Visible":True,"Name":f"Car {k}","Bindings":bind(Visible=f"if(isnull({p},0)>0,1,0)")})
B.append(rect("Window divider",0,44+3*RH-2.5,W,3,ORANGE,Visible=f"if({v('From')}>4,1,0)"))
def screen(n,items): return {"RenderingSkip":0,"Name":n,"InGameScreen":True,"IdleScreen":True,"PitScreen":True,"ScreenId":uid(n),"AllowOverlays":True,"IsForegroundLayer":False,"IsOverlayLayer":False,"OverlayTriggerExpression":{"Expression":""},"ScreenEnabledExpression":{"Expression":""},"OverlayMaxDuration":0,"OverlayMinDuration":0,"IsBackgroundLayer":False,"BackgroundColor":"#FF000000","Items":items,"MinimumRefreshIntervalMS":0.0}
meta={"ScreenCount":2.0,"InGameScreensIndexs":[0,1],"IdleScreensIndexs":[0,1],"MainPreviewIndex":0,"IsOverlay":False,"OverlaySizeWarning":False,"MetadataVersion":2.0,"EnableOnDashboardMessaging":True,"PitScreensIndexs":[0,1],"PreferredTouchMode":1,"SimHubVersion":"9.12.6","Category":"iRacing","Title":NAME,"Description":"Screen 1: fuel. Screen 2: class standings. 800x480, iRacing.","Author":"BP-Racing","Width":800.0,"Height":480.0,"DashboardVersion":"1.0"}
d={"Variables":{"DashboardVariables":V},"DashboardDebugManager":{},"Version":2,"Id":uid("dash"),"BaseHeight":H,"BaseWidth":W,"BackgroundColor":"#FF000000","Screens":[screen("Fuel",A),screen("Standings",B)],"SnapToGrid":False,"HideLabels":True,"ShowForeground":True,"ForegroundOpacity":100.0,"ShowBackground":True,"BackgroundOpacity":100.0,"ShowBoundingRectangles":False,"GridSize":10,"Images":[],"Metadata":meta,"ShowOnScreenControls":True,"IsOverlay":False,"EnableClickThroughOverlay":True,"EnableOnDashboardMessaging":True,"UseStrictJSIsolation":True,"UseStrictJSIsolationWarning":False}
with zipfile.ZipFile(HERE/f"{NAME}.simhubdash","w",zipfile.ZIP_DEFLATED) as z:
    def add(name,data): z.writestr(zipfile.ZipInfo(f"{NAME}/{name}",(2026,12,31,0,0,0)),data,zipfile.ZIP_DEFLATED)
    add(f"{NAME}.djson",json.dumps(d,separators=(",",":")))
    add(f"{NAME}.djson.metadata",json.dumps(meta,indent=2))
    add(f"{NAME}.djson.png",(HERE/"thumbnail.png").read_bytes())
print(f"{NAME}.simhubdash: {len(V)} variables, {len(d['Screens'])} screens")
