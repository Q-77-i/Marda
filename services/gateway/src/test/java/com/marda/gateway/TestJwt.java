package com.marda.gateway;

import com.nimbusds.jose.jwk.source.ImmutableSecret;
import com.nimbusds.jose.jwk.source.JWKSource;
import com.nimbusds.jose.proc.SecurityContext;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.oauth2.jwt.JwsHeader;
import org.springframework.security.oauth2.jwt.JwtClaimsSet;
import org.springframework.security.oauth2.jwt.JwtEncoder;
import org.springframework.security.oauth2.jwt.JwtEncoderParameters;
import org.springframework.security.oauth2.jwt.NimbusJwtEncoder;

import javax.crypto.SecretKey;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.time.Instant;

final class TestJwt {

    static final String SECRET = "test-secret-0123456789abcdef0123456789";

    private TestJwt() {
    }

    static String token(String subject) {
        return encode(JwtClaimsSet.builder()
                .subject(subject)
                .issuedAt(Instant.now())
                .expiresAt(Instant.now().plusSeconds(3600)));
    }

    /** 签名正确但缺 exp 的 token：网关必须拒绝（Python 侧 require exp。 */
    static String tokenWithoutExpiry(String subject) {
        return encode(JwtClaimsSet.builder().subject(subject));
    }

    /** 签名正确但缺 sub 的 token：网关必须拒绝（不能落到 NPE → 500）。 */
    static String tokenWithoutSubject() {
        Instant now = Instant.now();
        return encode(JwtClaimsSet.builder()
                .issuedAt(now)
                .expiresAt(now.plusSeconds(3600)));
    }

    private static String encode(JwtClaimsSet.Builder claims) {
        SecretKey key = new SecretKeySpec(SECRET.getBytes(StandardCharsets.UTF_8), "HmacSHA256");
        JWKSource<SecurityContext> jwkSource = new ImmutableSecret<>(key);
        JwtEncoder encoder = new NimbusJwtEncoder(jwkSource);
        JwsHeader header = JwsHeader.with(MacAlgorithm.HS256).build();
        return encoder.encode(JwtEncoderParameters.from(header, claims.build())).getTokenValue();
    }
}
