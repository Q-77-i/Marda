import { describe, expect, it } from "vitest";

import { cachedImage, clearImageCache, rememberImage } from "@/lib/image-cache";

describe("消息图片 objectURL 缓存", () => {
  it("超过上限淘汰最早的一条", () => {
    clearImageCache();
    for (let index = 0; index <= 100; index += 1) {
      rememberImage(`k${index}`, `blob:${index}`);
    }

    expect(cachedImage("k0")).toBeUndefined();
    expect(cachedImage("k100")).toBe("blob:100");
  });

  it("clearImageCache 清空全部", () => {
    rememberImage("a", "blob:a");
    rememberImage("b", "blob:b");

    clearImageCache();

    expect(cachedImage("a")).toBeUndefined();
    expect(cachedImage("b")).toBeUndefined();
  });
});
