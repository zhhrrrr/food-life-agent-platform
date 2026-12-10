package com.foodlife.gateway.filter;

import com.foodlife.gateway.properties.GatewayAuthProperties;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.context.properties.bind.Bindable;
import org.springframework.boot.context.properties.bind.Binder;
import org.springframework.boot.env.YamlPropertySourceLoader;
import org.springframework.cloud.gateway.filter.GatewayFilterChain;
import org.springframework.core.env.StandardEnvironment;
import org.springframework.core.io.ClassPathResource;
import org.springframework.core.io.FileSystemResource;
import org.springframework.core.io.Resource;
import org.springframework.data.redis.core.ReactiveHashOperations;
import org.springframework.data.redis.core.ReactiveStringRedisTemplate;
import org.springframework.http.HttpStatus;
import org.springframework.mock.http.server.reactive.MockServerHttpRequest;
import org.springframework.mock.web.server.MockServerWebExchange;
import reactor.core.publisher.Flux;
import reactor.core.publisher.Mono;
import reactor.test.StepVerifier;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.AbstractMap;
import java.util.concurrent.atomic.AtomicReference;
import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;

class GatewayAuthFilterTest {
    private final ReactiveStringRedisTemplate redis = mock(ReactiveStringRedisTemplate.class);
    @SuppressWarnings("unchecked")
    private final ReactiveHashOperations<String, Object, Object> hashes = mock(ReactiveHashOperations.class);
    private final GatewayAuthFilter filter = new GatewayAuthFilter(new GatewayAuthProperties(), redis);

    @Test void validSessionDoesNotTurnDownstreamFailureIntoUnauthorized() {
        when(redis.opsForHash()).thenReturn(hashes);
        when(hashes.entries(anyString())).thenReturn(Flux.just(new AbstractMap.SimpleEntry<>("id", "1")));
        var exchange = MockServerWebExchange.from(MockServerHttpRequest.get("/api/trade/orders").header("authorization", "test"));
        StepVerifier.create(filter.filter(exchange, value -> Mono.error(new IllegalStateException("downstream unavailable"))))
                .expectErrorMessage("downstream unavailable").verify();
        assertThat(exchange.getResponse().getStatusCode()).isNotEqualTo(HttpStatus.UNAUTHORIZED);
    }

    @Test void redisFailureStillRejectsRequestWithoutCallingBusinessService() {
        when(redis.opsForHash()).thenReturn(hashes);
        when(hashes.entries(anyString())).thenReturn(Flux.error(new IllegalStateException("redis unavailable")));
        var exchange = MockServerWebExchange.from(MockServerHttpRequest.get("/api/trade/orders").header("authorization", "test"));
        GatewayFilterChain chain = mock(GatewayFilterChain.class);
        StepVerifier.create(filter.filter(exchange, chain)).verifyComplete();
        assertThat(exchange.getResponse().getStatusCode()).isEqualTo(HttpStatus.UNAUTHORIZED);
        verifyNoInteractions(chain);
    }

    @Test void publicRequestCannotForwardForgedIdentityOrInternalServiceHeaders() {
        var exchange = MockServerWebExchange.from(MockServerHttpRequest.get("/health")
                .header("x-user-id", "999").header("x-internal-call", "true").header("x-internal-secret", "forged"));
        AtomicReference<org.springframework.web.server.ServerWebExchange> forwarded = new AtomicReference<>();
        StepVerifier.create(filter.filter(exchange, value -> { forwarded.set(value); return Mono.empty(); })).verifyComplete();
        assertThat(forwarded.get().getRequest().getHeaders()).doesNotContainKeys("x-user-id", "x-internal-call", "x-internal-secret");
    }

    @ParameterizedTest
    @ValueSource(strings = {"/api/package/42", "/api/package/of/shop?shopId=71",
            "/api/package/trade-snapshot/42", "/api/package/trade-snapshots?packageIds=42,43"})
    void catalogPackageQueriesAllowAnonymousRequests(String path) {
        var exchange = MockServerWebExchange.from(MockServerHttpRequest.get(path));
        GatewayFilterChain chain = mock(GatewayFilterChain.class);
        when(chain.filter(any())).thenReturn(Mono.empty());
        StepVerifier.create(filter.filter(exchange, chain)).verifyComplete();
        verify(chain).filter(any());
        verifyNoInteractions(redis);
    }

    @ParameterizedTest
    @ValueSource(strings = {"/api/package/private", "/api/package/trade-snapshot/private",
            "/api/package/trade-snapshots/private", "/api/package/42/stock/occupy",
            "/api/favorites/shops", "/api/reviews/my/order/7", "/api/trade/orders/7"})
    void publicPackageQueriesDoNotExemptOtherPaths(String path) {
        var exchange = MockServerWebExchange.from(MockServerHttpRequest.get(path));
        GatewayFilterChain chain = mock(GatewayFilterChain.class);
        StepVerifier.create(filter.filter(exchange, chain)).verifyComplete();
        assertThat(exchange.getResponse().getStatusCode()).isEqualTo(HttpStatus.UNAUTHORIZED);
        verifyNoInteractions(chain, redis);
    }

    @Test void localAndNacosConfigsUseTheSameExplicitPackageExemptions() throws IOException {
        Path root = Files.isDirectory(Path.of("deploy", "nacos")) ? Path.of(".") : Path.of("..");
        Path nacos = root.resolve("deploy/nacos/configs");
        assertPackageExemptions(new ClassPathResource("application-local.yml"), "food.gateway.auth");
        assertPackageExemptions(new FileSystemResource(nacos.resolve("food-gateway-service.yaml")), "food.gateway.auth");
        assertPackageExemptions(new FileSystemResource(root.resolve(
                "food-business-service/food-business-app/src/main/resources/application-local.yml")), "food.auth");
        assertPackageExemptions(new FileSystemResource(nacos.resolve("food-business-service.yaml")), "food.auth");
    }

    private void assertPackageExemptions(Resource resource, String prefix) throws IOException {
        var environment = new StandardEnvironment();
        new YamlPropertySourceLoader().load("package-auth-test", resource)
                .forEach(environment.getPropertySources()::addFirst);
        assertThat(Binder.get(environment).bind(prefix + ".exclude-paths", Bindable.listOf(String.class)).get())
                .filteredOn(path -> path.startsWith("/api/package/"))
                .containsExactlyInAnyOrder("/api/package/{id:[0-9]+}", "/api/package/of/shop",
                        "/api/package/trade-snapshot/{id:[0-9]+}", "/api/package/trade-snapshots");
    }
}
