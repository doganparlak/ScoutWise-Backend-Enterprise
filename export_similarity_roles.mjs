// Run from backend root with node --experimental-strip-types export_similarity_roles.mjs <web-root>
import {execFileSync} from 'node:child_process';
import {writeFileSync} from 'node:fs';
import {resolve} from 'node:path';
const lib=resolve(process.argv[2],'src/lib');
const {discoveryPresets}=await import(lib+'/discovery-presets.ts');
const {searchBudgets}=await import(lib+'/discovery-weights.ts');
const categories=JSON.parse(execFileSync(process.env.PYTHON || 'python3',['-c','from scoutwise_pro_module.discovery import discovery_config; import json; print(json.dumps(discovery_config()["categories"]))']));
const profiles=discoveryPresets.map(p=>{
 const selected=categories.filter(({key})=>['passing','security'].includes(key)||(key==='goalkeeping')===p.positions.includes('GK'));
 const {weights,groupWeights}=searchBudgets(selected,p.weights,p.groups,p);
 return {id:p.id,positions:p.positions,budget:selected.map(c=>[weights[c.key],Object.fromEntries(c.groups.map(g=>[g.key,groupWeights[g.key]]))])};
});
writeFileSync('scoutwise_pro_module/similarity_roles.json','[\n'+profiles.map(p=>JSON.stringify(p)).join(',\n')+'\n]\n');
