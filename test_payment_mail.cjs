const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const token = crypto.randomBytes(32).toString('hex');
const digest = x => crypto.createHash('sha256').update(x).digest();
const data = {PMP_TOKEN_SHA256: digest(token).toString('hex')};
const sent = [];
const ctx = vm.createContext({
  PropertiesService: {getScriptProperties: () => ({
    getProperty: k => data[k], setProperty: (k,v) => data[k]=v,
    getProperties: () => data, deleteProperty: k => delete data[k]})},
  Utilities: {DigestAlgorithm:{SHA_256:1}, computeDigest: (_,x) => Array.from(new Int8Array(digest(x)))},
  ContentService: {MimeType:{JSON:1},createTextOutput: s => ({setMimeType: () => JSON.parse(s)})},
  LockService: {getScriptLock: () => ({tryLock: () => true, releaseLock: () => {}})},
  MailApp: {sendEmail: (...args) => sent.push(args)}
});
vm.runInContext(fs.readFileSync('pmp_payment_mail.gs','utf8'), ctx);
const example = {id:'a'.repeat(32),token,email:'buyer@example.org',provider:'PayPal',amount:'19.00 USD',
                 paid_kst:'2026-12-17 09:42:06',expires_kst:'2027-03-24 09:40:21',months:3};
const send = fields => ctx.doPost({postData:{contents:JSON.stringify({...example, ...fields})}});
for (const bad of [{token:'0'.repeat(64)},{email:'test@example.org\nbcc: spam'},{months:0},{provider:'Other'},{amount:'-1 USD'}]) {
  assert.equal(send(bad).ok,false);
}
assert.equal(sent.length,0);
assert.equal(send({to:'elsewhere@example.com'}).ok,true);
assert.equal(send({}).id,example.id);
assert.equal(sent.length,1);
assert.equal(sent[0][0],'songodinfo1@gmail.com');
for (const v of [example.email,example.amount,example.expires_kst,'3개월',example.paid_kst]) assert(sent[0][2].includes(v));
assert(!sent[0].join(' ').includes(token));
console.log('Mail template, fixed destination, validation, deduplication OK (simulated mailer)');
