package io.supportflow.customer.security;

import io.supportflow.common.api.ResultCode;
import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.exception.BizException;
import io.jsonwebtoken.Claims;
import io.supportflow.common.auth.JwtKeyRing;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;


/**
 * JWT 解析（与 user-service 共用密钥）。
 */
@Component
public class JwtTokenParser {

    private final JwtKeyRing jwt;

    public JwtTokenParser(String secret) {
        this(secret, "");
    }

    @Autowired
    public JwtTokenParser(@Value("${supportflow.auth.jwt-secret}") String secret,
                          @Value("${SUPPORTFLOW_JWT_SECONDARY_SECRET:}") String secondarySecret) {
        this.jwt = new JwtKeyRing(secret, secondarySecret);
    }

    public LoginUser requireLoginUser(String authorization) {
        if (authorization == null || !authorization.startsWith("Bearer ")) {
            throw new BizException(ResultCode.UNAUTHORIZED);
        }
        try {
            Claims claims = jwt.verify(authorization.substring(7));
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
