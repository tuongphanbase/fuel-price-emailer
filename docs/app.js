// Fills the page from docs/latest.json, which the bot rewrites when something changes.
// Read straight from the repo so the page shows the newest prices without a Pages deploy.
const RAW = 'https://raw.githubusercontent.com/tuongphanbase/fuel-price-emailer/main/docs/latest.json';
const STATUS_TEXT = {
  'ok': ['Hoạt động bình thường', 'success'],
  'fuel price source unavailable': ['Không đọc được giá', 'warning'],
};
const NOTES = {
  'fuel price source unavailable':
    'Lần chạy gần nhất không đọc được bảng giá từ Petrolimex lẫn webgia.com. Bot sẽ thử lại ở lần chạy sau.',
};

const p2 = (n) => String(n).padStart(2, '0');
function timeAgo(d){
  const m = Math.floor((Date.now() - d.getTime()) / 60000);
  if(m < 1) return 'vừa xong';
  if(m < 60) return `${m} phút trước`;
  const h = Math.floor(m / 60);
  if(h < 24) return `${h} giờ trước`;
  return `${Math.floor(h / 24)} ngày trước`;
}
function when(iso, ago){
  if(!iso) return '—';
  const d = new Date(iso);
  if(isNaN(d)) return iso;
  const text = `${p2(d.getHours())}:${p2(d.getMinutes())} ${p2(d.getDate())}/${p2(d.getMonth() + 1)}`;
  return ago ? `${text} · ${timeAgo(d)}` : text;
}
const vnd = (v) => v == null ? '—' : v.toLocaleString('vi-VN');

async function getJson(url){
  try{
    const res = await fetch(url, {cache: 'no-store'});
    return res.ok ? await res.json() : null;
  }catch(e){ return null; }
}

async function load(){
  const state = document.getElementById('state');
  const data = (await getJson(`${RAW}?_=${Date.now()}`)) || (await getJson('latest.json'));
  if(!data){ state.textContent = 'Chưa có dữ liệu'; return; }
  const [label, cls] = STATUS_TEXT[data.status] || [data.status || 'Không rõ', 'warning'];
  state.textContent = label;
  state.className = `tag ${cls}`;
  document.getElementById('asof').textContent = when(data.as_of, false);
  document.getElementById('changed').textContent = when(data.last_change_at, true);
  document.getElementById('emailed').textContent = data.last_email_at ? when(data.last_email_at, true) : 'chưa gửi';
  const rows = document.getElementById('rows');
  if(data.prices && data.prices.length){
    rows.replaceChildren(...data.prices.map((p) => {
      const tr = document.createElement('tr');
      [[p.name, ''], [vnd(p.zone1), 'num'], [vnd(p.zone2), 'num']].forEach(([text, c]) => {
        const td = document.createElement('td');
        td.textContent = text;
        if(c) td.className = c;
        tr.appendChild(td);
      });
      return tr;
    }));
  }
  const note = NOTES[data.status];
  if(note){
    const el = document.getElementById('note');
    el.textContent = note;
    el.hidden = false;
  }
}
load();
