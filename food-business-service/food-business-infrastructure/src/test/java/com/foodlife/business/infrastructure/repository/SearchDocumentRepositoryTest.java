package com.foodlife.business.infrastructure.repository;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.MybatisSqlSessionFactoryBuilder;
import com.foodlife.business.infrastructure.dao.IMealPackageMapper;
import com.foodlife.business.infrastructure.dao.IShopCategoryMapper;
import com.foodlife.business.infrastructure.dao.IShopMapper;
import com.foodlife.business.infrastructure.dao.IShopReviewMapper;
import org.apache.ibatis.mapping.Environment;
import org.apache.ibatis.transaction.jdbc.JdbcTransactionFactory;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DriverManagerDataSource;

import java.util.UUID;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;

class SearchDocumentRepositoryTest {

    @Test
    void packageExportPagesSkipPackagesOwnedByOfflineShops() {
        var source = new DriverManagerDataSource(
                "jdbc:h2:mem:" + UUID.randomUUID() + ";MODE=MySQL;DB_CLOSE_DELAY=-1", "sa", "");
        var jdbc = new JdbcTemplate(source);
        jdbc.execute("""
                CREATE TABLE shop(id BIGINT PRIMARY KEY, name VARCHAR(64), category_id BIGINT,
                    images VARCHAR(64), area VARCHAR(64), address VARCHAR(64), longitude DOUBLE,
                    latitude DOUBLE, avg_price BIGINT, sold INT, comments INT, score INT,
                    open_hours VARCHAR(64), status INT, create_time TIMESTAMP, update_time TIMESTAMP)
                """);
        jdbc.execute("""
                CREATE TABLE meal_package(id BIGINT PRIMARY KEY, shop_id BIGINT, name VARCHAR(64),
                    description VARCHAR(64), cover_image VARCHAR(64), price BIGINT, original_price BIGINT,
                    stock INT, sold INT, status INT, use_rule VARCHAR(64), create_time TIMESTAMP, update_time TIMESTAMP)
                """);
        jdbc.update("INSERT INTO shop(id, name, status) VALUES (1, 'Offline shop', 0), (2, 'Active shop', 1)");
        jdbc.update("""
                INSERT INTO meal_package(id, shop_id, name, status, stock, sold)
                VALUES (1, 1, 'Offline offer', 1, 100, 25), (2, 2, 'Active offer', 1, 0, 45)
                """);
        var configuration = new MybatisConfiguration();
        configuration.setMapUnderscoreToCamelCase(true);
        configuration.setEnvironment(new Environment("test", new JdbcTransactionFactory(), source));
        configuration.addMapper(IShopMapper.class);
        configuration.addMapper(IShopCategoryMapper.class);
        configuration.addMapper(IMealPackageMapper.class);
        configuration.addMapper(IShopReviewMapper.class);

        try (var session = new MybatisSqlSessionFactoryBuilder().build(configuration).openSession()) {
            var repository = new SearchDocumentRepository(
                    session.getMapper(IShopMapper.class), session.getMapper(IShopCategoryMapper.class),
                    session.getMapper(IMealPackageMapper.class), session.getMapper(IShopReviewMapper.class));

            assertNull(repository.findPackageDocument(1L));
            var page = repository.listPackageDocuments(1, 0);

            assertEquals(1, page.size());
            assertEquals("package-2", page.get(0).getId());
            assertEquals(repository.findPackageDocument(2L).getContent(), page.get(0).getContent());
            assertFalse(page.get(0).getMetadata().containsKey("stock"));
            assertFalse(page.get(0).getMetadata().containsKey("sold"));
        }
    }
}
