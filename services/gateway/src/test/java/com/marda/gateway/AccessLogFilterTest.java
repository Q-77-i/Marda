package com.marda.gateway;

import org.junit.jupiter.api.Test;

import static org.assertj.core.api.Assertions.assertThat;

/** request_id 采信规则（P5-J9）：形状合法才透传，否则生成新的。 */
class AccessLogFilterTest {

    @Test
    void 合法的客户端_request_id_原样保留() {
        assertThat(AccessLogFilter.requestIdOrNew("req-1234_ab.cd"))
                .isEqualTo("req-1234_ab.cd");
        assertThat(AccessLogFilter.requestIdOrNew("550e8400-e29b-41d4-a716-446655440000"))
                .isEqualTo("550e8400-e29b-41d4-a716-446655440000");
    }

    @Test
    void 超长或含非法字符时重新生成() {
        assertThat(AccessLogFilter.requestIdOrNew("x".repeat(65))).isNotEqualTo("x".repeat(65));
        assertThat(AccessLogFilter.requestIdOrNew("bad id with spaces")).doesNotContain(" ");
        assertThat(AccessLogFilter.requestIdOrNew("short")).doesNotContain("short");
        assertThat(AccessLogFilter.requestIdOrNew(null)).hasSize(36);
        assertThat(AccessLogFilter.requestIdOrNew("")).hasSize(36);
    }
}
