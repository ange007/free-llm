import assert from 'node:assert/strict';
import {rulesetFor} from '../runner.js';
const native=[{permission:'*',pattern:'*',action:'ask'},{permission:'read',pattern:'*',action:'allow'},{permission:'edit',pattern:'private/*',action:'deny'},{permission:'bash',pattern:'dangerous *',action:'deny'}];
for(const role of ['implementer','tester','planner','reviewer']) {
 const rules=rulesetFor(role,'write',[],native,[]);
 assert.deepEqual(rules.slice(0,native.length),native);
 assert(rules.some(r=>r.permission==='fl_orchestrate'&&r.action==='deny'));
 assert(!rules.some(r=>r.permission==='edit'&&r.action==='allow'));
 if(role!=='implementer')assert(rules.some(r=>r.permission==='edit'&&r.action==='deny'));
 if(['planner','reviewer'].includes(role))assert(rules.some(r=>r.permission==='bash'&&r.action==='deny'));
}
assert(!rulesetFor('tester','write',[],native,[]).some(r=>r.permission==='bash'&&r.pattern==='*'&&r.action==='deny'));
assert(rulesetFor('implementer','read',[],native).some(r=>r.permission==='edit'&&r.action==='deny'));
// OpenCode 2.x permission names (bash -> shell, task -> subagent): every plugin rule also exists under the 2.x name,
// right after the 1.x one, with the same pattern and action.
{
 const last=(rules,perm,pattern)=>rules.filter(r=>r.permission===perm&&(pattern===undefined||r.pattern===pattern)).at(-1)?.action;
 const planner=rulesetFor('planner','write',[],native,[]);
 assert.equal(last(planner,'shell','*'),'deny','2.x: a read-only stage denies the shell');
 assert.equal(last(planner,'subagent','*'),'deny','2.x: subagents are denied');
 const tester=rulesetFor('tester','write',[],native,['npm test']);
 assert.equal(last(tester,'shell','npm test'),'allow','2.x: the configured test command is allowed for the tester');
 assert.equal(last(tester,'bash','npm test'),'allow','1.x: the configured test command is still allowed');
 assert.equal(last(tester,'shell','dangerous *'),'deny','2.x: a native shell denial re-appended last still wins');
 assert.deepEqual(tester.slice(0,native.length),native,'the leading native copy is unchanged');
 for(const [i,r] of tester.entries()) if(r.permission==='shell'&&i>=native.length) {
  const prev=tester[i-1]; assert(prev.permission==='bash'&&prev.pattern===r.pattern&&prev.action===r.action,'each 2.x rule follows its 1.x twin');
 }
 assert(!rulesetFor('implementer','write',[],native,['npm test']).some(r=>(r.permission==='shell'||r.permission==='bash')&&r.action==='allow'),'the implementer gets no shell grant under either name');
 // 2.x code mode ("execute") is denied to every stage that does not write; the write implementer keeps it.
 for(const role of ['planner','reviewer','tester']) assert.equal(last(rulesetFor(role,'write',[],native,['npm test']),'execute','*'),'deny',`${role}: no execute`);
 assert.equal(last(rulesetFor('implementer','read',[],native),'execute','*'),'deny','a read-mode implementer: no execute');
 assert.notEqual(last(rulesetFor('implementer','write',[],native),'execute','*'),'deny','the write implementer keeps execute');
}
{
 const {MANAGED_AGENTS,v2AgentFields,staleAgentFields}=await import('../default-config.js');
 const fields=v2AgentFields(MANAGED_AGENTS['fl-planner']);
 assert(fields.permissions.some(r=>r.action==='shell'&&r.effect==='deny')&&fields.permissions.some(r=>r.action==='subagent'&&r.effect==='deny'),'managed agents deny shell/subagent under the 2.x names too');
 // A registry agent that OpenCode normalized to 2.x names only is not reported stale for bash/task.
 const normalized={system:fields.system,mode:fields.mode,hidden:fields.hidden,steps:fields.steps,permissions:fields.permissions.filter(r=>r.action!=='bash'&&r.action!=='task')};
 assert.deepEqual(staleAgentFields(normalized,MANAGED_AGENTS['fl-planner']),[],'2.x-only names are not stale');
 const legacy={...normalized,permissions:fields.permissions.filter(r=>r.action!=='shell'&&r.action!=='subagent')};
 assert.deepEqual(staleAgentFields(legacy,MANAGED_AGENTS['fl-planner']),[],'1.x-only names are not stale');
}
console.log('all native permission inheritance tests passed');
