// Standalone Google Apps Script. Only MailApp.sendEmail is used.
// Set PMP_TOKEN_SHA256 in Script Properties to the SHA-256 hex digest of
// the server token. The owner address cannot be supplied by an HTTP request.
const OWNER = 'songodinfo1@gmail.com';

function response(data) {
  return ContentService.createTextOutput(JSON.stringify(data))
    .setMimeType(ContentService.MimeType.JSON);
}

function digest(value) {
  return Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, value)
    .map(b => ('0' + ((b + 256) % 256).toString(16)).slice(-2)).join('');
}

function doPost(e) {
  const reject = () => response({ok: false});
  const raw = e && e.postData && e.postData.contents;
  if (!raw || raw.length > 4096) return reject();
  let item;
  try { item = JSON.parse(raw); } catch (_) { return reject(); }
  const props = PropertiesService.getScriptProperties();
  if (!item || typeof item.token !== 'string' || !/^[a-f0-9]{64}$/.test(item.token) ||
      digest(item.token) !== props.getProperty('PMP_TOKEN_SHA256')) return reject();

  const stamp = /^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/;
  if (!['id','email','amount','paid_kst','expires_kst'].every(k => typeof item[k] === 'string') ||
      !/^[a-f0-9]{32}$/.test(item.id) || !['PayPal','Lemon Squeezy'].includes(item.provider) ||
      ![3,6,12].includes(item.months) || !/^\d{1,12}\.\d{2} [A-Z]{3}$/.test(item.amount) ||
      !stamp.test(item.paid_kst) || !stamp.test(item.expires_kst) ||
      item.email.length > 255 || !/^[^@\s\x00-\x1f]+@[^@\s\x00-\x1f]+$/.test(item.email)) return reject();

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return reject();
  try {
    const key = 'sent_' + item.id;
    if (!props.getProperty(key)) {
      const subject = '[PMP EN] ' + item.months + '개월 이용권 결제 완료 · ' + item.amount;
      const body = [
        'PMP EN 프리미엄 이용권 결제가 완료되었습니다.', '',
        '구매자 이메일  ' + item.email,
        '결제금액  ' + item.amount,
        '이용기간  ' + item.months + '개월',
        '만료일  ' + item.expires_kst + ' (한국시간)',
        '결제일  ' + item.paid_kst + ' (한국시간)',
        '결제수단  ' + item.provider, '',
        '알림 번호  ' + item.id
      ].join('\n');
      MailApp.sendEmail(OWNER, subject, body);
      props.setProperty(key, String(Date.now()));
      // Delayed retries can arrive after a successful delivery.
      const cutoff = Date.now() - 90 * 86400000;
      const stored = props.getProperties();
      Object.keys(stored).filter(k => k.startsWith('sent_') && Number(stored[k]) < cutoff)
        .forEach(k => props.deleteProperty(k));
    }
    return response({ok: true, id: item.id});
  } finally {
    lock.releaseLock();
  }
}
