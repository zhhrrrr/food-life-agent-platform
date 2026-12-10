package com.foodlife.business.infrastructure.repository;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.MybatisSqlSessionFactoryBuilder;
import com.foodlife.business.domain.discovery.model.DiscoveryQuery;
import com.foodlife.business.infrastructure.dao.IBusinessDiscoveryMapper;
import org.apache.ibatis.mapping.Environment;
import org.apache.ibatis.session.SqlSession;
import org.apache.ibatis.transaction.jdbc.JdbcTransactionFactory;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DriverManagerDataSource;

import java.math.BigDecimal;
import java.util.List;
import java.util.UUID;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class BusinessDiscoveryRepositoryTest {

    private SqlSession session;
    private BusinessDiscoveryRepository repository;

    @BeforeEach
    void seedCurrentBusinessData() {
        var source = new DriverManagerDataSource("jdbc:h2:mem:" + UUID.randomUUID()
                + ";MODE=MySQL;DB_CLOSE_DELAY=-1", "sa", "");
        var jdbc = new JdbcTemplate(source);
        jdbc.execute("CREATE TABLE shop_category(id BIGINT PRIMARY KEY, name VARCHAR(64))");
        jdbc.execute("""
                CREATE TABLE shop(
                    id BIGINT PRIMARY KEY, name VARCHAR(128), category_id BIGINT, area VARCHAR(64),
                    address VARCHAR(255), avg_price BIGINT, sold INT, comments INT, score INT,
                    open_hours VARCHAR(64), status INT
                )
                """);
        jdbc.execute("""
                CREATE TABLE meal_package(
                    id BIGINT PRIMARY KEY, shop_id BIGINT, name VARCHAR(128), description VARCHAR(512),
                    price BIGINT, original_price BIGINT, stock INT, sold INT, status INT, use_rule VARCHAR(512)
                )
                """);
        jdbc.update("INSERT INTO shop_category VALUES (1, 'Hot Pot')");
        jdbc.update("""
                INSERT INTO shop VALUES
                  (1, 'Low Rank', 1, 'Downtown', '1 Main', 9000, 5, 1, 41, '10-20', 1),
                  (2, 'Top Rank', 1, 'Downtown', '2 Main', 6500, 100, 1, 48, '10-20', 1),
                  (3, 'Disabled', 1, 'Downtown', '3 Main', 500, 200, 1, 50, '10-20', 0),
                  (4, 'Tied Rank', 1, 'West', '4 Main', 6500, 100, 1, 48, '10-20', 1),
                  (5, 'Similar Area', 1, 'Downtown East', '5 Main', 8000, 30, 1, 49, '10-20', 1),
                  (6, 'Unpriced', 1, 'West', '6 Main', NULL, 0, 0, NULL, '10-20', 1)
                """);
        jdbc.update("""
                INSERT INTO meal_package VALUES
                  (1, 1, 'Popular', 'Lunch', 9999, 10000, 20, 100, 1, 'Dine in'),
                  (2, 3, 'Inactive Shop', 'Lunch', 1, NULL, 20, 500, 1, 'Dine in'),
                  (3, 2, 'Sold Out', 'Lunch', 1, NULL, 0, 500, 1, 'Dine in'),
                  (4, 2, 'Disabled', 'Lunch', 1, NULL, 20, 500, 0, 'Dine in'),
                  (5, 4, 'Tied Rank', 'Lunch', 6999, 8000, 20, 200, 1, 'Dine in'),
                  (6, 2, 'Top Rank', 'Lunch', 6999, 8000, 20, 200, 1, 'Dine in'),
                  (7, 99, 'No Shop', 'Lunch', 1, NULL, 20, 500, 1, 'Dine in')
                """);
        var config = new MybatisConfiguration();
        config.setMapUnderscoreToCamelCase(true);
        config.setEnvironment(new Environment("test", new JdbcTransactionFactory(), source));
        config.addMapper(IBusinessDiscoveryMapper.class);
        session = new MybatisSqlSessionFactoryBuilder().build(config).openSession();
        repository = new BusinessDiscoveryRepository(session.getMapper(IBusinessDiscoveryMapper.class));
    }

    @AfterEach
    void closeSession() {
        if (session != null) {
            session.close();
        }
    }

    @Test
    void ranksShopsBeforePagingAndKeepsStableTieOrder() {
        var first = repository.discover(query("shop", "sales_desc", 1, 2));
        assertEquals(List.of(2L, 4L), first.ids());
        assertEquals(5L, first.total());
        assertEquals("food_shop_index", first.items().get(0).getSource());
        assertEquals("Hot Pot", first.items().get(0).getCategory());
        assertEquals(100, first.items().get(0).getMetadata().get("sold"));
        assertEquals(List.of(5L, 1L), repository.discover(query("shop", "sales_desc", 2, 2)).ids());
        assertEquals(List.of(5L, 2L, 4L, 1L, 6L), repository.discover(query("shop", "rating", 1, 10)).ids());
        assertEquals(List.of(2L, 4L, 5L, 1L, 6L), repository.discover(query("shop", "price_asc", 1, 10)).ids());
        assertEquals(List.of(1L, 5L, 2L, 4L, 6L), repository.discover(query("shop", "price_desc", 1, 10)).ids());
        var emptyPage = repository.discover(query("shop", "price_desc", 5, 10));
        assertTrue(emptyPage.items().isEmpty());
        assertEquals(5L, emptyPage.total());
    }

    @Test
    void filtersPackagesByTheirOwnPriceAndTheLiveShopFacts() {
        var result = repository.discover(new DiscoveryQuery("package", List.of("Downtown"), null, 7000L,
                6500L, 6500L, new BigDecimal("4.8"), "price_asc", 1, 10, false, 0,
                List.of(), List.of(1L, 2L, 3L, 4L, 5L, 6L, 7L)));
        assertEquals(List.of(6L), result.ids());
        assertEquals(1L, result.total());
        var document = result.items().get(0);
        assertEquals("package-6", document.getId());
        assertEquals("food_package_index", document.getSource());
        assertEquals("Downtown", document.getMetadata().get("area"));
        assertEquals(6500L, document.getMetadata().get("avgPrice"));
        assertEquals(6999L, document.getMetadata().get("price"));
        assertEquals(100, document.getMetadata().get("shopSold"));
        assertEquals(200, document.getMetadata().get("sold"));
        assertEquals(20, document.getMetadata().get("stock"));
        assertTrue(document.getContent().contains("Dine in"));
        assertEquals(List.of(5L, 6L, 1L), repository.discover(query("package", "sales_desc", 1, 10)).ids());
        assertEquals(List.of(1L, 5L, 6L), repository.discover(query("package", "price_desc", 1, 10)).ids());
    }

    @Test
    void filtersAreaByRecordedValueAndBindsArbitraryInput() {
        var exact = repository.discover(new DiscoveryQuery("shop", List.of("Downtown", "West"), null, null,
                null, null, null, "relevance", 1, 10, false, 0, null, null));
        assertEquals(List.of(1L, 2L, 4L, 6L), exact.ids());
        var unknown = repository.discover(new DiscoveryQuery("shop", List.of("Downtown' OR 1=1 --"), null, null,
                null, null, null, "relevance", 1, 10, false, 0, null, null));
        assertTrue(unknown.ids().isEmpty());
    }

    @Test
    void roundsMinimumRatingUpToTheNextStoredTenth() {
        var fractional = repository.discover(new DiscoveryQuery("shop", null, null, null, null, null,
                new BigDecimal("4.81"), "relevance", 1, 10, false, 0, null, null));
        assertEquals(List.of(5L), fractional.ids());
        var tiny = repository.discover(new DiscoveryQuery("shop", null, null, null, null, null,
                new BigDecimal("1e-2147483647"), "relevance", 1, 10, false, 0, null, null));
        assertEquals(List.of(1L, 2L, 4L, 5L), tiny.ids());
    }

    @Test
    void exhaustsEligibleCandidatesThroughBoundKeysets() {
        var first = repository.discover(candidates(0, 2));
        assertEquals(List.of(1L, 5L), first.ids());
        assertEquals(5L, first.nextAfterId());
        assertEquals(3L, first.total());
        assertTrue(first.items().isEmpty());
        var last = repository.discover(candidates(first.nextAfterId(), 2));
        assertEquals(List.of(6L), last.ids());
        assertNull(last.nextAfterId());
        assertEquals(3L, last.total());
        assertNull(repository.discover(candidates(0, 3)).nextAfterId());
        assertTrue(repository.discover(candidates(99, 2)).ids().isEmpty());
    }

    @Test
    void loadsOnlyActiveShopSnapshotsAndOmitsMissingIds() {
        var result = repository.shopSnapshots(List.of(2L, 3L, 7L, 2L));
        assertEquals(List.of("shop-2"), result.stream().map(doc -> doc.getId()).toList());
        assertEquals(6500L, result.get(0).getMetadata().get("avgPrice"));
        assertThrows(IllegalArgumentException.class, () -> repository.shopSnapshots(List.of()));
        assertThrows(IllegalArgumentException.class, () -> repository.shopSnapshots(List.of(0L)));
    }

    @Test
    void rejectsUnsupportedFiltersAndInvalidBounds() {
        assertThrows(IllegalArgumentException.class, () -> query("review", "relevance", 1, 20));
        assertThrows(IllegalArgumentException.class, () -> query("shop", "unknown", 1, 20));
        assertThrows(IllegalArgumentException.class, () -> query("shop", "rating", 0, 20));
        assertThrows(IllegalArgumentException.class, () -> query("shop", "rating", 1, 51));
        assertThrows(IllegalArgumentException.class, () -> candidates(0, 501));
        assertThrows(IllegalArgumentException.class, () -> candidates(-1, 10));
        assertThrows(IllegalArgumentException.class, () ->
                new DiscoveryQuery("shop", null, 7001L, 7000L, null, null, null,
                        "relevance", 1, 20, false, 0, null, null));
        assertThrows(IllegalArgumentException.class, () ->
                new DiscoveryQuery("shop", null, null, null, null, null, new BigDecimal("5.1"),
                        "relevance", 1, 20, false, 0, null, null));
    }

    private DiscoveryQuery query(String entity, String sort, int page, int pageSize) {
        return new DiscoveryQuery(entity, null, null, null, null, null, null, sort,
                page, pageSize, false, 0, null, null);
    }

    private DiscoveryQuery candidates(long afterId, int pageSize) {
        return new DiscoveryQuery("package", null, null, null, null, null, null, "sales_desc",
                1, pageSize, true, afterId, null, null);
    }
}
