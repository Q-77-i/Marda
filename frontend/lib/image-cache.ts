/**
 * 消息图片的 objectURL 缓存（P2-M6）。
 *
 * 鉴权图片只能先 fetch 成 blob 再 createObjectURL；同一张图反复渲染不应重复下载。
 * 但不能只增不减：长会话/多场次会一直占内存。这里给 FIFO 上限，登出时整体清空并
 * revoke（`clearImageCache`）；被淘汰的 URL 也 revoke，最多影响尚未完成解码的旧缩略图。
 */

const MAX_ENTRIES = 100;
const cache = new Map<string, string>();

export function cachedImage(key: string): string | undefined {
  return cache.get(key);
}

export function rememberImage(key: string, url: string): void {
  if (cache.size >= MAX_ENTRIES) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) {
      const oldUrl = cache.get(oldest);
      cache.delete(oldest);
      if (oldUrl) revoke(oldUrl);
    }
  }
  cache.set(key, url);
}

/** 登出 / 同源其他标签登出：必须把 blob URL 全部 revoke，不能留着 A 的图片。 */
export function clearImageCache(): void {
  for (const url of cache.values()) revoke(url);
  cache.clear();
}

function revoke(url: string): void {
  try {
    if (typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
      URL.revokeObjectURL(url);
    }
  } catch {
    // 旧浏览器/测试环境没有 revokeObjectURL：忽略
  }
}
