import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  Speaker,
  TTS_VOICE_KEY,
  chooseChineseVoice,
  parseSavedVoice,
  takeFirstSentence,
} from "@/lib/tts";

const { ttsTexts } = vi.hoisted(() => ({ ttsTexts: [] as string[] }));

vi.mock("@/lib/http", () => ({
  authorizedFetch: vi.fn(async (_url: string, init: RequestInit) => {
    ttsTexts.push(JSON.parse(String(init.body)).text as string);
    return {
      ok: true,
      json: async () => ({ ticket: "test-ticket" }),
    };
  }),
  responseError: vi.fn(async () => "tts error"),
}));

/** 够用的 <audio> 替身：记录 play/pause 与 src，手动触发 ended 推进队列。 */
class FakeAudio {
  static all: FakeAudio[] = [];
  static played: FakeAudio[] = [];

  src: string;
  preload = "";
  readyState = 0;
  duration = Number.NaN;
  ended = false;
  paused = true;
  onended: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onloadedmetadata: (() => void) | null = null;

  constructor(src: string) {
    this.src = src;
    FakeAudio.all.push(this);
  }

  load() {}

  pause() {
    this.paused = true;
  }

  removeAttribute() {
    this.src = "";
  }

  play() {
    this.paused = false;
    FakeAudio.played.push(this);
    return Promise.resolve();
  }

  finish() {
    this.ended = true;
    this.onended?.();
  }
}

beforeEach(() => {
  FakeAudio.all = [];
  FakeAudio.played = [];
  ttsTexts.length = 0;
  vi.stubGlobal("Audio", FakeAudio);
});

describe("Speaker 中断语义（P5-J9）", () => {
  it("同一节点两条助手消息（分片先到、终稿按序后到）都播完且不丢文本", async () => {
    const speaker = new Speaker();
    // 后端真实顺序（stream-render.ts）：两条 start/chunk 先到，节点结束才来两条 delta
    speaker.begin();
    speaker.push("答错缓冲足够长，第一句。");
    speaker.begin();
    speaker.push("题目正文也足够长，第一句。");
    speaker.push("题目还有后半段。");
    speaker.finish("答错缓冲足够长，第一句。");
    speaker.finish("题目正文也足够长，第一句。题目还有后半段。");

    await vi.waitFor(() => expect(FakeAudio.played.length).toBeGreaterThanOrEqual(1));
    const first = FakeAudio.played[0];
    // 第一条仍在播（不是被 pause + 清 src 的旧行为）
    expect(first.paused).toBe(false);
    expect(first.src).not.toBe("");

    // 两条消息的每一句都发过 TTS，没有把第二条误当成第一条的尾巴
    expect(ttsTexts[0]).toContain("答错缓冲");
    expect(ttsTexts.join("")).toContain("题目正文");
    expect(ttsTexts.join("")).toContain("后半段");

    // 依次推进播放，最终两条消息的音频都播过
    for (let guard = 0; guard < 20 && FakeAudio.played.length < 2; guard += 1) {
      const current = FakeAudio.played[FakeAudio.played.length - 1];
      if (current && !current.ended) current.finish();
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
    expect(FakeAudio.played.length).toBeGreaterThanOrEqual(2);
    speaker.stop();
  });

  it("一次性 speak 仍然打断在播内容（切换语音模式/点播当前题）", async () => {
    const speaker = new Speaker();
    speaker.speak("先播这一条足够长的消息。");
    await vi.waitFor(() => expect(FakeAudio.played).toHaveLength(1));
    const first = FakeAudio.played[0];

    speaker.speak("换播另一条足够长的消息。");

    expect(first.paused).toBe(true);
    await vi.waitFor(() => expect(FakeAudio.played).toHaveLength(2));
    speaker.stop();
  });
});

describe("首句切分（TTS 提前合成）", () => {
  it("在标点处切出首句，保留剩余", () => {
    expect(
      takeFirstSentence("你提到的对抗性用例很扎实，但我想听听另一面：如果重做"),
    ).toEqual({
      sentence: "你提到的对抗性用例很扎实，但我想听听另一面：",
      rest: "如果重做",
    });
  });

  it("短句并到下一句，避免为碎片单独请求 TTS", () => {
    const result = takeFirstSentence("好。这一句足够长。");
    expect(result?.sentence).toBe("好。这一句足够长。");
  });

  it("没有完整句子返回 null（继续攒）", () => {
    expect(takeFirstSentence("还没有说完")).toBeNull();
    expect(takeFirstSentence("好。")).toBeNull();
  });
});

describe("浏览器语音降级", () => {
  it("优先 zh-CN", () => {
    const voices = [
      { lang: "en-US", name: "A" },
      { lang: "zh-TW", name: "B" },
      { lang: "zh-CN", name: "C" },
    ];
    expect(chooseChineseVoice(voices)?.name).toBe("C");
  });

  it("没有 zh-CN 时退回任意中文（兼容 zh_CN 写法）", () => {
    expect(chooseChineseVoice([{ lang: "en-US" }, { lang: "zh_TW" }])?.lang).toBe(
      "zh_TW",
    );
  });

  it("没有中文音色返回 null（交给系统默认音色）", () => {
    expect(chooseChineseVoice([{ lang: "en-US" }])).toBeNull();
    expect(chooseChineseVoice([])).toBeNull();
  });

  it("避开搞怪音色，优先自然的中文音色", () => {
    const voices = [
      { lang: "zh-CN", name: "Grandma" },
      { lang: "zh-CN", name: "Tingting" },
      { lang: "zh-CN", name: "Eddy" },
    ];
    expect(chooseChineseVoice(voices)?.name).toBe("Tingting");
  });

  it("Enhanced 变体优先于普通变体", () => {
    const voices = [
      { lang: "zh-CN", name: "Tingting" },
      { lang: "zh-CN", name: "Tingting (Enhanced)" },
    ];
    expect(chooseChineseVoice(voices)?.name).toBe("Tingting (Enhanced)");
  });

  it("没有 zh-CN 时，zh-TW/zh-HK 里也避开搞怪音色", () => {
    const voices = [
      { lang: "zh-TW", name: "Grandpa" },
      { lang: "zh-TW", name: "Meijia" },
    ];
    expect(chooseChineseVoice(voices)?.name).toBe("Meijia");
  });
});

describe("音色偏好持久化", () => {
  it("键名与空值归一", () => {
    expect(TTS_VOICE_KEY).toBe("marda.ttsVoice");
    expect(parseSavedVoice(null)).toBeNull();
    expect(parseSavedVoice("  ")).toBeNull();
    expect(parseSavedVoice("  Tingting  ")).toBe("Tingting");
  });
});
