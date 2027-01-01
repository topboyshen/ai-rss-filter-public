// This function is injected into the pinned module. Keep it self-contained.
// Field definitions: SH_XM_LB, ipo.statusTransform and ipoDetail on
// https://www.sse.com.cn/xhtml/home/2021public/querySearch/search_listingRenewal.js
function sseProject(row) {
  const clean = (value) => typeof value === 'string' ? value.trim() : '';
  const code = (value) => Number.isSafeInteger(value) ? String(value) : clean(value);
  const stage = code(row.currStatus);
  let revision = /^(?:[1-9]|10)$/.test(stage) ? stage : 'unknown';
  const result = (value, choices, fallback) => {
    const key = code(value);
    const empty = value == null || (typeof value === 'string' && !key);
    if ((!key && !empty) || !Object.hasOwn(choices, key)) {
      revision += '-unknown';
      return fallback + '（待核实）';
    }
    revision += '-' + (key || 'none');
    return choices[key];
  };
  function status() {
    switch (stage) {
      case '1': return '已受理';
      case '2': return '已问询';
      case '3':
        return result(row.commitiResult, {
          1: '上市委会议通过', 2: '有条件通过', 3: '上市委会议未通过', 6: '暂缓审议',
        }, '上市委会议');
      case '4': return '提交注册';
      case '5':
        return result(row.registeResult, { 1: '注册生效', 2: '不予注册', 3: '终止注册' }, '注册结果');
      case '6': return '已发行';
      case '7':
        return result(row.suspendStatus, { 1: '中止(财报更新)', 2: '中止(其他事项)', '': '中止及财报更新' }, '中止');
      case '8': return '终止';
      case '9':
        return result(row.commitiResult, { 4: '复审委会议通过', 5: '复审委会议未通过' }, '复审委会议');
      case '10': return '补充审核';
      default: return '审核状态待核实';
    }
  }
  const id = code(row.stockAuditNum);
  if (!/^\d+$/.test(id)) throw new Error('Invalid SSE project identifier');
  const issuer = row.stockIssuer?.[0] ?? {};
  const name = clean(issuer.s_issueCompanyFullName) || clean(row.stockAuditName);
  if (!name) throw new Error('Missing SSE issuer and project names');

  // Restore the positions expected by the original template. A project may
  // have two sponsors or no appraiser. Never shift a name into another role.
  const firms = Array.isArray(row.intermediary) ? row.intermediary : [];
  const intermediary = ['1', '2', '3', '4'].map((role) => {
    const names = firms.filter((firm) => code(firm?.i_intermediaryType) === role)
      .map((firm) => clean(firm.i_intermediaryName)).filter(Boolean);
    if (!names.length && role === '4') return null;
    return { i_intermediaryName: [...new Set(names)].join('、') || '—' };
  });
  // The application caches by article link. Keep the SSE identity intact,
  // varying only with effective status and the official revision timestamp.
  const statusText = status();
  const stamp = code(row.updateDate);
  const detailUrl = 'https://www.sse.com.cn/listing/renewal/ipo/index_listing_detail.shtml?auditId=' + id
    + '&rssStage=' + revision + (/^\d{14}$/.test(stamp) ? '&rssUpdate=' + stamp : '');
  return {
    ...row, stockIssuer: [issuer], stockAuditName: name, intermediary,
    statusText, detailUrl,
  };
}

export function patchSseRenewal(source, replace) {
  source = replace(source,
    'const s=[`全部`,`已受理`,`已询问`,`通过`,`未通过`,`提交注册`,`补充审核`,`注册结果`,`中止`,`终止`],c=',
    sseProject.toString() + '\nconst c=');
  source = replace(source, 'link:r,item:', 'link:`https://www.sse.com.cn/listing/renewal/ipo/`,item:');
  source = replace(source,
    '.data.result.map(e=>({title:`【${s[e.currStatus]}】',
    '.data.result.map(sseProject).map(e=>({title:`【${e.statusText}】');
  source = replace(source, 'currStatus:s[e.currStatus]', 'currStatus:e.statusText');
  source = replace(source, 'link:`https://kcb.sse.com.cn/renewal/xmxq/index.shtml?auditId=${e.stockAuditNum}`',
    'link:e.detailUrl');
  return replace(source, 'href:`http://kcb.sse.com.cn/renewal/xmxq/index.shtml?auditId=${e.stockAuditNum}`',
    'href:e.detailUrl');
}
