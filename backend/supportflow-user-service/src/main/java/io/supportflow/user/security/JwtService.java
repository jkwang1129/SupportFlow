package io.supportflow.user.security;

import io.supportflow.common.api.ResultCode;
import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.exception.BizException;
import io.jsonwebtoken.Claims;
import io.jsonwebtoken.Jwts;
import io.supportflow.common.auth.JwtKeyRing;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

import java.util.Date;
import java.util.UUID;

/**
 * JWT 签发与解析（HS256）。
 */
@Service
public class JwtService {

    private final JwtKeyRing jwt;
    private final long expireSeconds;

    public JwtService(String secret, long expireSeconds) {
        this(secret, "", expireSeconds);
    }

    @Autowired
    public JwtService(
            @Value("${supportflow.auth.jwt-secret}") String secret,
            @Value("${SUPPORTFLOW_JWT_SECONDARY_SECRET:}") String secondarySecret,
            @Value("${supportflow.auth.jwt-expire-seconds:7200}") long expireSeconds
    ) {
        this.jwt = new JwtKeyRing(secret, secondarySecret);
        this.expireSeconds = expireSeconds;
    }

    /**
     * 签发访问令牌。
     */
    public String createToken(LoginUser user) {
        Date now = new Date();
        Date expireAt = new Date(now.getTime() + expireSeconds * 1000L);
        return Jwts.builder()
                .id(UUID.randomUUID().toString())
                .subject(String.valueOf(user.userId()))
                .claim("uno", user.userNo())
                .claim("name", user.name())
                .claim("type", user.userType())
                .claim("tnt", user.tenantCode() == null ? "" : user.tenantCode())
                .issuedAt(now)
                .expiration(expireAt)
                .signWith(jwt.signingKey())
                .compact();
    }

    /**
     * 解析令牌；非法/过期抛未认证异常。
     */
    public LoginUser parseToken(String token) {
        try {
            Claims claims = jwt.verify(token);
            return new LoginUser(
                    Long.parseLong(claims.getSubject()),
                    claims.get("uno", String.class),
                    claims.get("name", String.class),
                    claims.get("type", Integer.class),
                    claims.get("tnt", String.class)
            );
        } catch (Exception e) {
            throw new BizException(ResultCode.UNAUTHORIZED);
        }
    }
}
