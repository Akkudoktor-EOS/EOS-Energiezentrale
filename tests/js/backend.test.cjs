const test=require('node:test');
const assert=require('node:assert/strict');
const backend=require('./backend.cjs');

test('a failed operation names its reason and leaves the backend usable',()=>{
  assert.throws(()=>backend('unknown',{}),/ValueError: Unknown test operation/);
  assert.throws(()=>backend('profileCheck',{}),/Traceback/);
  assert.deepEqual(backend('profileRequests',[]),[]);
});
