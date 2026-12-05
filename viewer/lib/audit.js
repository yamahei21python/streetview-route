// 道幅監査の純関数（DOM に触らない）。
export const WIDTH_CAUTION_M = 4.0; // 2t(1.94m)+余裕。これ未満は目視確認。

export function auditMapFrom(payload) {
  const map = {};
  (payload.items || []).forEach(function (item) {
    const width = item.width || {};
    if (width.width_m == null) return;
    map[item.seq] = {
      width_m: Number(width.width_m),
      raw_m: width.raw_width_m == null ? null : Number(width.raw_width_m),
      confidence: width.confidence == null ? null : Number(width.confidence),
    };
  });
  return map;
}

export function widthSummary(audit, cautionM) {
  const limit = cautionM == null ? WIDTH_CAUTION_M : cautionM;
  const values = Object.keys(audit || {}).map(function (key) {
    return audit[key].width_m;
  });
  if (!values.length) return null;
  const narrow = values.filter(function (value) {
    return value < limit;
  }).length;
  return {
    min: Math.min.apply(null, values),
    max: Math.max.apply(null, values),
    narrow: narrow,
    count: values.length,
    limit: limit,
  };
}

export function summaryText(summary) {
  if (!summary) return "";
  const base =
    "推定幅 " +
    summary.min.toFixed(1) +
    "〜" +
    summary.max.toFixed(1) +
    "m";
  return summary.narrow
    ? base +
        " ・ " +
        summary.limit.toFixed(1) +
        "m 未満 " +
        summary.narrow +
        " 枚（要目視確認）"
    : base;
}
