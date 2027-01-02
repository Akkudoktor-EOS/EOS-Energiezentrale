/* Render tests consume the actual Python backend contract, not duplicated JS policy. */
const fs=require('node:fs'),path=require('node:path'),{Worker,MessageChannel,receiveMessageOnPort}=require('node:worker_threads');
const root=path.join(__dirname,'../..');
const python=[process.env.PYTHON,path.join(root,'.venv/Scripts/python.exe'),path.join(root,'.venv/bin/python')]
  .find(value=>value&&fs.existsSync(value))??'python';
const script=`import json,sys
from datetime import datetime,timezone
from custom_components.eos_energiezentrale.energy.accounting.report_values import amount_values,current_day_values
from custom_components.eos_energiezentrale.energy.views.status import view_state
from custom_components.eos_energiezentrale.energy.views.presentation import daily_pv_forecast,plan_events,node_problems
from custom_components.eos_energiezentrale.energy.views.charge import charge_plan
from custom_components.eos_energiezentrale.energy.views.pv import pv_effects,pv_hours,pv_now,weather_days
from custom_components.eos_energiezentrale.energy.measurements.diagnostics import source_diagnostics
args=json.load(sys.stdin)
now=datetime.fromtimestamp(args.get('now',0)/1000,timezone.utc)
op=args['operation']
if op=='amount': result=amount_values(args['data'])
elif op=='grid_observation':
    from custom_components.eos_energiezentrale.energy.measurements.grid_observation import analyse
    result=analyse(args['data'])
    result.pop('samples',None)
elif op=='report': result=current_day_values(args['data'],args.get('historical'),args.get('consumers',['house','heat','car']))
elif op=='view': result=view_state(args['data'],now)
elif op=='dailySolar': result=daily_pv_forecast(args['data'],now,args['zone'])
elif op=='planEvents': result=plan_events(args['data'],now)
elif op=='chargePlan': result=charge_plan(args['data'],now,args.get('pv_price_ct'))
elif op=='pvHours': result=pv_hours(args['data'],args.get('weather'),now,args['zone'])
elif op=='pvDays': result=weather_days(args.get('weather'),args['data'],args.get('measured'),now,args['zone'])
elif op=='pvEffects': result=pv_effects(args['data'],now)
elif op=='pvNow': result=pv_now(args['data'],now)
elif op=='nodeProblems': result=node_problems(args['data'],args.get('vehicles',[]))
elif op=='sourceDiagnostics': result=source_diagnostics(args['data'],now)
elif op=='overviewValues':
    from zoneinfo import ZoneInfo
    from custom_components.eos_energiezentrale.energy.views.overview_layout import live_values,tile_values,validate_layout
    layout=validate_layout(args['data']);local=now.astimezone(ZoneInfo(args.get('zone','Europe/Berlin')))
    result={**live_values(layout,args.get('snapshot',{}),now),**tile_values(layout,args.get('reports',{}),args.get('previous'),local)}
elif op=='appliances':
    import tempfile
    from pathlib import Path
    from zoneinfo import ZoneInfo
    from custom_components.eos_energiezentrale.energy.control.appliances import Appliances
    class Home:
        def state(self,_): return {'state':'on'}
    with tempfile.TemporaryDirectory() as directory:
        appliances=Appliances(Path(directory),ZoneInfo('Europe/Berlin'));appliances.load()
        for row in args['data']:
            identity=appliances.configure(row['config'],now);action=row.get('action')
            if action: appliances.schedule(identity,now)
            if action=='start': appliances.start(identity,Home(),now);appliances.tick(Home(),None,now)
        def rows(name,hours):
            from datetime import timedelta
            return [{'type':'DDBCInstruction','resource_id':name,'execution_time':(now+timedelta(hours=at)).isoformat(),'operation_mode_id':mode,
                     'operation_mode_factor':1} for at,mode in ((-.1,'OFF'),(hours[0],'RUN'),(hours[1],'OFF'))]
        names=list(appliances.devices())
        plan={'generated_at':now.isoformat(),'instructions':[item for index,name in enumerate(names) if args.get('planned',[])[index:index+1] for item in rows(name,args['planned'][index])]}
        result=appliances.view(plan,now)
elif op=='balancedDiagnostics':
    from custom_components.eos_energiezentrale.energy.measurements.consumption import ConsumptionBalance,apply_balance
    data=args['data'];data['live']=apply_balance(dict(data['live']),ConsumptionBalance().update(data['live'],now))
    result=source_diagnostics(data,now)
elif op=='profileCurves':
    from custom_components.eos_energiezentrale.energy.eos.profile_view import curve_views,standard_curves
    item=args['data'];kind=item['device_type'];row=item['row'];reference=item.get('reference');peers=item.get('peers',[])
    result={'curves':curve_views(kind,item['document'],row,peers=peers),
            'reference':{'curves':curve_views(kind,reference,row,peers=peers),'standard':standard_curves(kind,reference,row,peers)} if reference else None}
elif op=='profileCurve':
    from custom_components.eos_energiezentrale.bridge.profiles import validated
    from custom_components.eos_energiezentrale.energy.eos.profile_view import curve_view
    item=args['data'];request=validated(item['request'])
    result=curve_view(request['device_type'],request['key'],request['document'],item['row'],request['value'],request['cleared'],request['points'],request['shown'],item.get('peers',[]))
elif op=='operatingView':
    from custom_components.eos_energiezentrale.energy.eos.profile_maps import operating_point_view
    result=operating_point_view(args['data']['document'])
elif op=='profileCheck':
    from custom_components.eos_energiezentrale.bridge.profiles import run_check,validated
    result=run_check(validated(args['data']))
elif op=='profileRequests':
    from custom_components.eos_energiezentrale.bridge.profiles import validated
    result=[]
    for item in args['data']:
        try: validated(item);result.append(True)
        except ValueError: result.append(False)
elif op=='writes':
    import tempfile
    from datetime import timedelta
    from pathlib import Path
    from zoneinfo import ZoneInfo
    from custom_components.eos_energiezentrale.energy.control.write_monitor import WriteMonitor
    from custom_components.eos_energiezentrale.energy.sdk.contracts import WriteDurability
    from custom_components.eos_energiezentrale.energy.views.writes import report_request,write_report
    zone=ZoneInfo('Europe/Berlin');result=[]
    # One call answers every request of a test file: {site: {devices, commands, requests}}.
    for name,data in args['data'].items():
        with tempfile.TemporaryDirectory() as directory:
            moment=[now]
            monitor=WriteMonitor(Path(directory)/'writes.sqlite3',lambda: moment[0])
            listeners={}
            for device in data.get('devices',[]):
                moment[0]=now-timedelta(days=device.get('days_ago',0))
                figure=device.get('durability')
                durability=WriteDurability(**{**figure,'volatile':frozenset(figure.get('volatile',[]))}) if figure else None
                listeners[device['key']]=monitor.watch(device['key'],device['key'].split(':')[0],device.get('name'),None,durability)
            for command in data.get('commands',[]):
                moment[0]=now-timedelta(hours=command.get('hours_ago',0))
                listeners[command['device']](command['setting'],command['value'])
            moment[0]=now
            for values in data['requests']:
                _,_,wanted=report_request(values,now,zone)
                result.append([name,values,write_report(monitor.read(lambda keys,totals: wanted),values,now,zone)])
elif op=='plantCheck':
    from datetime import date
    sys.path.insert(0,'tests')
    from helpers.plant_data import ZONE,example,system
    from custom_components.eos_energiezentrale.energy.checks.report import Data,report
    from custom_components.eos_energiezentrale.energy.views.plant_check import plant_check_summary,plant_check_view
    def run(data):
        checked=report(data)
        return {'checked_at':data.now.isoformat(),'duration_s':.2,'problems':[],
                'items':[item.to_dict() for item in checked.items],'tips':[tip.to_dict() for tip in checked.tips],
                'potential':checked.potential,'systems':checked.systems}
    # One call answers every view of a test file: {name: {site, dismissed, checking, problems, curtailed, meters, summary}}; a
    # summary is the short form every snapshot carries, curtailed what the yearly calculation found out, meters the ones of EOS.
    # One system stopped at zero, one without any value since.
    first,today=date(2026,6,1),date(2026,8,20)
    stopped=Data(now,ZONE,latitude=50.,producers=(system('Dach',12.,first,today),
        system('Garage',6.,first,today,lambda day:0. if day>=date(2026,8,15) else 1.),
        system('Schuppen',3.,first,date(2026,8,12))))
    found={'example':run(example()),'stopped':run(stopped),'empty':run(Data(now,ZONE)),'none':None}
    result={}
    for name,wanted in args['data'].items():
        last=(run(Data(now,ZONE,curtailed=wanted.get('curtailed'),meters=wanted.get('meters')))
              if {'curtailed','meters'} & wanted.keys() else found[wanted['site']])
        if last: last={**last,'problems':wanted.get('problems',[])}
        hidden={item['signature']:item['check'] for item in (last or {}).get('items',[])
                if item['check'] in wanted.get('dismissed',[])}
        result[name]=(plant_check_summary(last,hidden) if wanted.get('summary')
                      else plant_check_view(last,hidden,wanted.get('checking',False)))
elif op=='whatIf':
    sys.path.insert(0,'tests')
    from helpers.whatif import last_run
    from custom_components.eos_energiezentrale.energy.views.what_if import what_if_view,what_if_summary
    # {name: {run, chosen, market, germany, checking, base_w, findings, first, summary}}; first: before any run.
    result={}
    for name,wanted in args['data'].items():
        stored=None if wanted.get('first') else last_run(**wanted.get('run',{}))
        market={'consent':True,'loaded':True,'failed':False,**wanted.get('market',{})}
        result[name]=(what_if_summary(stored) if wanted.get('summary') else what_if_view(
            stored,wanted.get('chosen',{}),market,wanted.get('germany',True),wanted.get('checking',False),
            wanted.get('base_w'),wanted.get('findings',())))
else: raise ValueError('Unknown test operation')
print(json.dumps(result,allow_nan=False))`;
// Importing the backend (with Home Assistant) takes seconds, so one Python process answers all requests of a
// test process. The script runs in a new namespace per request; only imported modules stay loaded.
// The answers have a pipe of their own: whatever else writes to stdout (a thread, a library) goes to stderr.
const server=`import contextlib,io,json,os,sys,traceback
code=compile(sys.argv[1],'backend.cjs','exec')
answers,path=os.fdopen(os.dup(1),'w'),sys.path[:]
os.dup2(2,1)
for line in sys.stdin:
    sys.stdin,output,sys.path[:]=io.StringIO(line),io.StringIO(),path
    try:
        with contextlib.redirect_stdout(output): exec(code,{'__name__':'__main__'})
        answer={'result':output.getvalue()}
    except Exception: answer={'error':traceback.format_exc()}
    print(json.dumps(answer),file=answers,flush=True)`;
const TIMEOUT_MS=60_000;
let running=null;
function start(){
  const {port1,port2}=new MessageChannel(),signal=new Int32Array(new SharedArrayBuffer(8));  // [answered, process id]
  const worker=new Worker(path.join(__dirname,'backend_worker.cjs'),
    {workerData:{python,server,script,cwd:root,port:port2,signal},transferList:[port2]});
  worker.unref();  // The Python process ends with the test process, which closes its input.
  return {worker,port:port1,signal};
}
function stop(){
  const {worker,signal}=running,pid=Atomics.load(signal,1);
  running=null;worker.terminate();
  // A process that hangs does not notice its closed input.
  if(pid)try{process.kill(pid,'SIGKILL');}catch{ /* It has just ended. */ }
}
/** One request, answered synchronously; a failed operation throws the Python traceback. */
function ask(input){
  running??=start();
  const {port,signal}=running;
  Atomics.store(signal,0,0);
  port.postMessage(input);
  const waited=Atomics.wait(signal,0,0,TIMEOUT_MS),answer=receiveMessageOnPort(port)?.message;
  if(!answer||answer.ended){stop();throw new Error(answer?.ended??`The Python backend did not answer (${waited})`);}
  if(answer.error)throw new Error(answer.error);
  return answer.result;
}
const cache=new Map();
module.exports=(operation,data,options={})=>{
  const input=JSON.stringify({operation,data,...options});
  if(!cache.has(input))cache.set(input,ask(input));
  return JSON.parse(cache.get(input));
};
