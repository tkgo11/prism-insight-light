import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {validateArtifact,specDigest} from '../evidence-artifact.mjs';
const head='a'.repeat(40),base='b'.repeat(40),stdout=head+'\n';
const expected={head_sha:head,base_sha:base,round:'R1',spec_sha256:specDigest('git-head-v1')};
const a={...expected,schema_version:1,spec_id:'git-head-v1',argv:['git','rev-parse','HEAD'],execution_id:'exec-1',run_id:'run-1',producer:'fixture',exit_code:0,stdout,stdout_sha256:createHash('sha256').update(stdout).digest('hex')};
test('rejects replay in identical scope even with a different run ID',()=>{assert.throws(()=>validateArtifact({...a,run_id:'run-2'},expected,[a]),/execution ID reused/);});
test('rejects cross-round replay and malformed history',()=>{assert.throws(()=>validateArtifact(a,expected,[{...a,round:'R2'}]),/execution ID reused/);assert.throws(()=>validateArtifact(a,expected,[null]),/invalid execution history/);});
test('fresh ID remains untrusted',()=>{assert.equal(validateArtifact({...a,execution_id:'exec-2'},expected,[a]).certification,'NOT_GRANTED');});

test('rejects sparse execution history instead of silently skipping missing entries',()=>{assert.throws(()=>validateArtifact(a,expected,new Array(1)),/invalid execution history/);});

test('rejects duplicate historical execution IDs even for a fresh artifact',()=>{assert.throws(()=>validateArtifact({...a,execution_id:'exec-2'},expected,[a,{...a,run_id:'run-3'}]),/duplicate execution IDs in history/);});

test('rejects inherited execution IDs in historical records',()=>{const inherited=Object.create({execution_id:'exec-1'});assert.throws(()=>validateArtifact({...a,execution_id:'exec-2'},expected,[inherited]),/invalid execution history/);});

test('rejects inherited artifact fields even when values match expected scope',()=>{for(const key of ["schema_version","spec_id","spec_sha256","argv","head_sha","base_sha","round","execution_id","run_id","producer","exit_code","stdout","stdout_sha256"]){const own={...a};delete own[key];const inherited=Object.assign(Object.create({[key]:a[key]}),own);assert.throws(()=>validateArtifact(inherited,expected),/missing own artifact fields/);}});

test('rejects inherited expected scope fields even when values match',()=>{for(const key of ['head_sha','base_sha','round','spec_sha256']){const own={...expected};delete own[key];const inherited=Object.assign(Object.create({[key]:expected[key]}),own);assert.throws(()=>validateArtifact(a,inherited),/missing own expected scope fields/);}});

test('rejects argv serialization spoofing, holes and accessor entries',()=>{const spoof=['wrong','command','here'];spoof.toJSON=()=>a.argv;const sparse=new Array(3);Object.setPrototypeOf(sparse,a.argv);const accessor=[...a.argv];Object.defineProperty(accessor,0,{get:()=>a.argv[0]});for(const argv of [spoof,sparse,accessor])assert.throws(()=>validateArtifact({...a,argv},expected),/command not allowlisted/);assert.equal(validateArtifact(a,expected).certification,'NOT_GRANTED');});

test('rejects coercible non-string spec IDs without invoking conversion',()=>{const trap={toString(){throw Error('conversion invoked');}};for(const id of [['git-head-v1'],new String('git-head-v1'),trap,Symbol('git-head-v1'),null]){assert.throws(()=>specDigest(id),/unknown spec/);assert.throws(()=>validateArtifact({...a,spec_id:id},expected),/unknown artifact schema or command spec/);}assert.equal(validateArtifact(a,expected).certification,'NOT_GRANTED');});

 test('rejects accessor-backed artifact and scope fields without invoking getters',()=>{for(const [source,pattern] of [[a,/missing own artifact fields/],[expected,/missing own expected scope fields/]]){for(const key of Object.keys(source)){const copy={...source};Object.defineProperty(copy,key,{get(){throw Error('getter invoked');}});assert.throws(()=>source===a?validateArtifact(copy,expected):validateArtifact(a,copy),pattern);}}});
