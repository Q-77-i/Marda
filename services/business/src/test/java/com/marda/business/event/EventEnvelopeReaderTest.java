package com.marda.business.event;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.datatype.jsr310.JavaTimeModule;
import com.marda.business.plan.web.FromReportRequest;
import jakarta.validation.Validation;
import jakarta.validation.Validator;
import org.junit.jupiter.api.Test;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * 事件信封解析的负例：合法 JSON、非法语义必须直送 DLT，不能在消费端 NPE 后重试 5 次。
 */
class EventEnvelopeReaderTest {

    private static final ObjectMapper MAPPER = new ObjectMapper()
            .registerModule(new JavaTimeModule())
            .setPropertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE);
    private static final Validator VALIDATOR =
            Validation.buildDefaultValidatorFactory().getValidator();
    private static final EventEnvelopeReader READER = new EventEnvelopeReader(MAPPER, VALIDATOR);

    @Test
    void null_payload_is_non_retryable() {
        assertThatThrownBy(() -> READER.read(
                envelope("null"), "interview.finalized", FromReportRequest.class))
                .isInstanceOf(NonRetryableEventException.class)
                .hasMessageContaining("payload");
    }

    @Test
    void null_weak_domain_element_is_non_retryable() {
        assertThatThrownBy(() -> READER.read(
                envelope(payload("[null]")), "interview.finalized", FromReportRequest.class))
                .isInstanceOf(NonRetryableEventException.class)
                .hasMessageContaining("校验失败");
    }

    @Test
    void missing_score_is_non_retryable() {
        assertThatThrownBy(() -> READER.read(
                envelope(payload("[{\"domain\":\"rag\",\"advice\":\"补检索\"}]")),
                "interview.finalized", FromReportRequest.class))
                .isInstanceOf(NonRetryableEventException.class)
                .hasMessageContaining("校验失败");
    }

    @Test
    void valid_payload_is_parsed() {
        ParsedEvent<FromReportRequest> event = READER.read(
                envelope(payload("[{\"domain\":\"rag\",\"score\":2.0}]")),
                "interview.finalized", FromReportRequest.class);

        assertThat(event.eventId().toString()).isEqualTo("11111111-1111-1111-1111-111111111111");
        assertThat(event.payload().interviewId()).isEqualTo("iv-1");
    }

    private static String envelope(String payload) {
        return """
                {
                  "event_id": "11111111-1111-1111-1111-111111111111",
                  "type": "interview.finalized",
                  "version": 1,
                  "occurred_at": "2026-11-10T11:59:30Z",
                  "producer": "marda-api",
                  "payload": %s
                }
                """.formatted(payload);
    }

    private static String payload(String weakDomains) {
        return """
                {
                  "interview_id": "iv-1",
                  "user_id": "u1",
                  "position": "Agent",
                  "interview_type": "tech",
                  "finished_at": "2026-11-10T11:59:30Z",
                  "report_id": "r-1",
                  "report_summary": {
                    "overall": 3.0,
                    "weak_domains": %s
                  }
                }
                """.formatted(weakDomains);
    }
}
