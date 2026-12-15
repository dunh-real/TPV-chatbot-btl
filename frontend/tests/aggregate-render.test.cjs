const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../js/app.js'), 'utf8');
function setup() {
  const box = {children: [], appendChild(node) { this.children.push(node); return node; }};
  let downloads = 0;
  const context = {
    $: () => box,
    esc: value => String(value == null ? '' : value).replace(/[&<>"']/g, x => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x])),
    el: (tag, attrs, html) => ({tag, html: html || '', children: [], appendChild(node) {this.children.push(node); return node;}}),
    validationPill: () => '',
    block: (title, count, body) => ({title, body}),
    downloadCard: () => {downloads++; return {download: true};},
    renderAggregateData: data => ({sourceData: data}),
    renderSections: () => {}, prettyJSON: JSON.stringify,
  };
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf('  function validationNode('), source.indexOf('  function listBlock(')), context);
  vm.runInContext(source.slice(source.indexOf('  function renderAggregate(data)'), source.indexOf("  $('#aggRun').addEventListener")), context);
  return {box, context, downloads: () => downloads};
}
test('incomplete aggregate displays message, structured warning and retained query data without download', () => {
  const s = setup();
  s.context.renderAggregate({missing_input:['Thiếu nguồn trang thiết bị'], final_answer:'Cần bổ sung nguồn trang thiết bị',
    data:{queries:[{query_id:'q1',row_count:1}]}, validation:{status:'warning',issues:[
      {type:'report_validation',section:'Tổng hợp báo cáo',severity:'warning',quote:'Thiếu nguồn trang thiết bị <script>'}]}});
  const output = JSON.stringify(s.box);
  assert.match(output, /Báo cáo chưa hoàn tất/);
  assert.match(output, /Cần bổ sung nguồn/);
  assert.match(output, /sourceData/);
  assert.match(output, /&lt;script&gt;/);
  assert.equal(s.downloads(),0);
  assert.doesNotMatch(output, /\\"severity\\":/);
});
test('final answer is shown when response has no sections', () => {
  const s=setup();
  s.context.renderAggregate({sections:[],final_answer:'Thông tin kết quả từ AI',validation:{status:'skipped'}});
  assert.match(JSON.stringify(s.box),/Thông tin kết quả từ AI/);
});
