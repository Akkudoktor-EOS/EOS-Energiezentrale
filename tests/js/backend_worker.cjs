/* Owns the Python process of backend.cjs. The caller blocks in Atomics.wait, so the pipes are served here. */
const {spawn}=require('node:child_process');
const {createInterface}=require('node:readline');
const {workerData}=require('node:worker_threads');
const {python,server,script,cwd,port,signal}=workerData;
const child=spawn(python,['-X','utf8','-c',server,script],{cwd,stdio:['pipe','pipe','pipe']});
Atomics.store(signal,1,child.pid??0);
let stderr='',ended=false;
const answer=message=>{port.postMessage(message);Atomics.store(signal,0,1);Atomics.notify(signal,0);};
const end=reason=>{if(!ended){ended=true;Atomics.store(signal,1,0);answer({ended:`${reason}\n${stderr}`});}};
child.stderr.setEncoding('utf8').on('data',text=>{stderr=(stderr+text).slice(-10000);});
child.stdin.on('error',()=>{});  // A process that ended is reported by 'close'.
child.on('error',error=>end(`Python did not start: ${error.message}`));
child.on('close',code=>end(`Python ended with code ${code}`));
createInterface({input:child.stdout}).on('line',line=>answer(JSON.parse(line)));
port.on('message',input=>{if(ended)answer({ended:`Python is not running\n${stderr}`});else child.stdin.write(input+'\n');});
