package com.foodlife.business.trigger.http;

import com.foodlife.business.domain.discovery.model.DiscoveryPage;
import com.foodlife.business.domain.discovery.model.DiscoveryQuery;
import com.foodlife.business.domain.discovery.repository.IBusinessDiscoveryRepository;
import com.foodlife.business.domain.search.model.SearchDocumentEntity;
import com.foodlife.business.trigger.exception.GlobalExceptionHandler;
import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.math.BigDecimal;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class BusinessDiscoveryControllerTest {

    private final IBusinessDiscoveryRepository repository = mock(IBusinessDiscoveryRepository.class);
    private final MockMvc mvc = MockMvcBuilders.standaloneSetup(new BusinessDiscoveryController(repository))
            .setControllerAdvice(new GlobalExceptionHandler())
            .build();

    @Test
    void bindsStructuredFiltersToTheRepositoryAndReturnsDocuments() throws Exception {
        when(repository.discover(any())).thenAnswer(call -> {
            var filters = call.getArgument(0, DiscoveryQuery.class);
            assertEquals(new DiscoveryQuery("package", List.of("Downtown", "West"), 0L, 7000L,
                    6000L, 6500L, new BigDecimal("4.8"), "price_asc", 2, 5, false, 0,
                    List.of(1L, 2L), List.of(13L, 14L)), filters);
            var document = new SearchDocumentEntity();
            document.setId("package-14");
            document.setTitle("Lunch");
            document.setContent("Lunch for two");
            document.setSource("food_package_index");
            document.setCategory("meal_package");
            document.setMetadata(Map.of("price", 6999));
            return new DiscoveryPage(List.of(document), List.of(14L), null, 8);
        });
        mvc.perform(get("/api/shop/discovery")
                        .param("entity", "package")
                        .param("areas", "Downtown", "West")
                        .param("minPriceCents", "0")
                        .param("maxPriceCents", "7000")
                        .param("minAvgPriceCents", "6000")
                        .param("maxAvgPriceCents", "6500")
                        .param("minRating", "4.8")
                        .param("sort", "price_asc")
                        .param("page", "2")
                        .param("pageSize", "5")
                        .param("shopIds", "1", "2")
                        .param("packageIds", "13,14"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.code").value("0000"))
                .andExpect(jsonPath("$.data.total").value(8))
                .andExpect(jsonPath("$.data.ids[0]").value(14))
                .andExpect(jsonPath("$.data.items[0].id").value("package-14"))
                .andExpect(jsonPath("$.data.items[0].metadata.price").value(6999));
    }

    @Test
    void acceptsCandidatePageLargerThanTheDocumentLimit() throws Exception {
        when(repository.discover(any())).thenAnswer(call -> {
            assertEquals(new DiscoveryQuery("shop", null, null, null, null, null, null,
                    "relevance", 1, 500, true, 42, null, null), call.getArgument(0));
            return new DiscoveryPage(List.of(), List.of(43L), 43L, 501);
        });
        mvc.perform(get("/api/shop/discovery")
                        .param("entity", "shop")
                        .param("idsOnly", "true")
                        .param("afterId", "42")
                        .param("pageSize", "500"))
                .andExpect(jsonPath("$.code").value("0000"))
                .andExpect(jsonPath("$.data.items").isEmpty())
                .andExpect(jsonPath("$.data.ids[0]").value(43))
                .andExpect(jsonPath("$.data.nextAfterId").value(43));
    }

    @Test
    void rejectsInvalidQueriesBeforeReadingBusinessData() throws Exception {
        mvc.perform(get("/api/shop/discovery").param("pageSize", "51").param("entity", "shop"))
                .andExpect(jsonPath("$.code").value("400"));
        mvc.perform(get("/api/shop/discovery").param("entity", "shop").param("minRating", "NaN"))
                .andExpect(jsonPath("$.code").value("400"));
        mvc.perform(get("/api/shop/discovery").param("entity", "shop").param("packageIds", "14"))
                .andExpect(jsonPath("$.code").value("400"));
        mvc.perform(get("/api/shop/discovery").param("entity", "coupon"))
                .andExpect(jsonPath("$.code").value("400"));
        mvc.perform(get("/api/shop/discovery/snapshots"))
                .andExpect(jsonPath("$.code").value("400"));
        verifyNoInteractions(repository);
    }

    @Test
    void returnsShopSnapshotsInTheStandardEnvelope() throws Exception {
        var document = new SearchDocumentEntity();
        document.setId("shop-2");
        document.setMetadata(Map.of("avgPrice", 6500));
        when(repository.shopSnapshots(List.of(2L, 3L))).thenReturn(List.of(document));
        mvc.perform(get("/api/shop/discovery/snapshots").param("shopIds", "2,3"))
                .andExpect(jsonPath("$.code").value("0000"))
                .andExpect(jsonPath("$.data[0].id").value("shop-2"))
                .andExpect(jsonPath("$.data[0].metadata.avgPrice").value(6500));
    }
}
