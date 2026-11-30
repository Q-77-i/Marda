package com.marda.gateway;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.security.config.Customizer;
import org.springframework.security.config.annotation.web.reactive.EnableWebFluxSecurity;
import org.springframework.http.HttpStatus;
import org.springframework.security.config.web.server.ServerHttpSecurity;
import org.springframework.security.oauth2.core.OAuth2TokenValidator;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.security.oauth2.jwt.JwtClaimValidator;
import org.springframework.security.oauth2.jwt.JwtValidators;
import org.springframework.security.oauth2.jwt.NimbusReactiveJwtDecoder;
import org.springframework.security.oauth2.jwt.ReactiveJwtDecoder;
import org.springframework.security.web.server.SecurityWebFilterChain;

import javax.crypto.SecretKey;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.util.Objects;

@Configuration
@EnableWebFluxSecurity
public class SecurityConfig {

    @Bean
    SecurityWebFilterChain securityWebFilterChain(ServerHttpSecurity http,
                                                 GatewayErrorWriter errors) {
        return http
                .csrf(ServerHttpSecurity.CsrfSpec::disable)
                .httpBasic(ServerHttpSecurity.HttpBasicSpec::disable)
                .formLogin(ServerHttpSecurity.FormLoginSpec::disable)
                .authorizeExchange(exchanges -> exchanges
                        // J8：指标端点内网放行（Prometheus 直接抓容器端口，不经过网关路由）。
                        .pathMatchers("/actuator/health", "/actuator/health/**", "/actuator/info",
                                "/actuator/prometheus")
                        .permitAll()
                        .anyExchange()
                        .authenticated())
                // 401/403 也走 J1 信封（默认实现是空 body，与网关自己的 429/503 不一致）。
                .exceptionHandling(handling -> handling
                        .authenticationEntryPoint((exchange, exception) -> errors.write(
                                exchange, HttpStatus.UNAUTHORIZED,
                                GatewayErrorWriter.UNAUTHORIZED, "未登录或登录已过期", null))
                        .accessDeniedHandler((exchange, denied) -> errors.write(
                                exchange, HttpStatus.FORBIDDEN,
                                GatewayErrorWriter.FORBIDDEN, "无权访问", null)))
                .oauth2ResourceServer(oauth2 -> oauth2
                        .jwt(Customizer.withDefaults())
                        .authenticationEntryPoint((exchange, exception) -> errors.write(
                                exchange, HttpStatus.UNAUTHORIZED,
                                GatewayErrorWriter.UNAUTHORIZED, "未登录或登录已过期", null)))
                .build();
    }

    @Bean
    ReactiveJwtDecoder jwtDecoder(@Value("${gateway.jwt.secret:}") String secret) {
        if (secret == null || secret.length() < 32) {
            throw new IllegalStateException("JWT_SECRET must be at least 32 characters");
        }
        SecretKey key = new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256");
        NimbusReactiveJwtDecoder decoder = NimbusReactiveJwtDecoder.withSecretKey(key)
                .macAlgorithm(MacAlgorithm.HS256)
                .build();
        // 默认 JwtTimestampValidator 在 exp 缺失时直接跳过校验；与 Python 侧
        // require=["exp","sub"] 对齐，缺任一 claim 都按 401 拒绝（缺 sub 还会在
        // UserIdentity 里 NPE → 500，必须先挡在安全层）。
        OAuth2TokenValidator<Jwt> requireExp = new JwtClaimValidator<>("exp", Objects::nonNull);
        OAuth2TokenValidator<Jwt> requireSub = new JwtClaimValidator<>(
                "sub", value -> value instanceof String subject && !subject.isBlank());
        decoder.setJwtValidator(
                JwtValidators.createDefaultWithValidators(requireExp, requireSub));
        return decoder;
    }
}
