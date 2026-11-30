package com.marda.business;

import org.flywaydb.core.Flyway;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.testcontainers.containers.PostgreSQLContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.SQLException;
import java.sql.Statement;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.UUID;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * J9 回滚演练：V3 的 down 脚本在 Testcontainers PG 上可执行、可验证。
 *
 * <p>不碰 HA 真库。两个关键语义：
 * ① 有跨用户重复 source_interview_id 时必须中止（旧全局唯一键表达不了这种数据）；
 * ② 无重复时恢复旧约束并清掉 Flyway V3 历史行（旧镜像只认识 V1/V2）。
 */
@Testcontainers
class RollbackMigrationIntegrationTest {

    private static final Path ROLLBACK = Path.of(
            "src/main/resources/db/rollback/V3__per_user_source_interview_rollback.sql");

    @Container
    static final PostgreSQLContainer<?> POSTGRES =
            new PostgreSQLContainer<>("postgres:16-alpine")
                    .withDatabaseName("marda_business")
                    .withUsername("marda")
                    .withPassword("marda");

    @BeforeEach
    void resetSchemaAndMigrate() throws Exception {
        try (Connection connection = connect(); Statement statement = connection.createStatement()) {
            statement.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;");
        }
        Flyway.configure()
                .dataSource(POSTGRES.getJdbcUrl(), POSTGRES.getUsername(), POSTGRES.getPassword())
                .locations("classpath:db/migration")
                .load()
                .migrate();
    }

    @Test
    void rollback_aborts_when_cross_user_duplicates_exist() throws Exception {
        try (Connection connection = connect()) {
            insertPlan(connection, UUID.randomUUID(), "u1", "iv-dup");
            insertPlan(connection, UUID.randomUUID(), "u2", "iv-dup");

            assertThatThrownBy(() -> executeRollback(connection))
                    .isInstanceOf(SQLException.class)
                    .hasMessageContaining("回滚中止");
            assertThat(constraintExists(connection, "uq_learning_plan_user_source_interview")).isTrue();
        }
    }

    @Test
    void rollback_restores_global_constraint_and_flyway_history() throws Exception {
        try (Connection connection = connect()) {
            insertPlan(connection, UUID.randomUUID(), "u1", "iv-single");
            insertSkip(connection, UUID.randomUUID(), "u1", "iv-skip-single");

            executeRollback(connection);

            assertThat(constraintExists(connection, "uq_learning_plan_user_source_interview")).isFalse();
            assertThat(constraintExists(connection, "uq_learning_plan_source_interview")).isTrue();
            assertThat(constraintExists(connection, "uq_learning_plan_skip_source_interview")).isTrue();
            assertThat(versionExists(connection, "3")).isFalse();

            assertThatThrownBy(() -> insertPlan(connection, UUID.randomUUID(), "u2", "iv-single"))
                    .isInstanceOf(SQLException.class)
                    .hasMessageContaining("uq_learning_plan_source_interview");
        }
    }

    private static Connection connect() throws SQLException {
        return DriverManager.getConnection(
                POSTGRES.getJdbcUrl(), POSTGRES.getUsername(), POSTGRES.getPassword());
    }

    private static void executeRollback(Connection connection) throws Exception {
        try (Statement statement = connection.createStatement()) {
            statement.execute(Files.readString(ROLLBACK));
        }
    }

    private static boolean constraintExists(Connection connection, String name) throws SQLException {
        try (PreparedStatement statement = connection.prepareStatement(
                "SELECT count(*) FROM pg_constraint WHERE conname = ?")) {
            statement.setString(1, name);
            try (var result = statement.executeQuery()) {
                result.next();
                return result.getInt(1) > 0;
            }
        }
    }

    private static boolean versionExists(Connection connection, String version) throws SQLException {
        try (PreparedStatement statement = connection.prepareStatement(
                "SELECT count(*) FROM flyway_schema_history WHERE version = ?")) {
            statement.setString(1, version);
            try (var result = statement.executeQuery()) {
                result.next();
                return result.getInt(1) > 0;
            }
        }
    }

    private static void insertPlan(
            Connection connection, UUID id, String userId, String sourceInterviewId)
            throws SQLException {
        try (PreparedStatement statement = connection.prepareStatement("""
                INSERT INTO learning_plan
                    (id, user_id, source_interview_id, goal, status, version,
                     idempotency_key, request_hash, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """)) {
            Timestamp now = Timestamp.from(Instant.parse("2026-11-11T00:00:00Z"));
            statement.setObject(1, id);
            statement.setString(2, userId);
            statement.setString(3, sourceInterviewId);
            statement.setString(4, "goal");
            statement.setString(5, "active");
            statement.setLong(6, 1);
            statement.setString(7, sourceInterviewId);
            statement.setString(8, "hash");
            statement.setTimestamp(9, now);
            statement.setTimestamp(10, now);
            statement.executeUpdate();
        }
    }

    private static void insertSkip(
            Connection connection, UUID id, String userId, String sourceInterviewId)
            throws SQLException {
        try (PreparedStatement statement = connection.prepareStatement("""
                INSERT INTO learning_plan_skip
                    (id, user_id, source_interview_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """)) {
            statement.setObject(1, id);
            statement.setString(2, userId);
            statement.setString(3, sourceInterviewId);
            statement.setString(4, "NO_WEAK_DOMAINS");
            statement.setTimestamp(5, Timestamp.from(Instant.parse("2026-11-11T00:00:00Z")));
            statement.executeUpdate();
        }
    }
}
