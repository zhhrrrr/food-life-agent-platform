package com.foodlife.business.trigger.http;

import com.foodlife.business.domain.discovery.model.DiscoveryPage;
import com.foodlife.business.domain.discovery.model.DiscoveryQuery;
import com.foodlife.business.domain.discovery.repository.IBusinessDiscoveryRepository;
import com.foodlife.business.domain.search.model.SearchDocumentEntity;
import com.foodlife.business.types.response.Response;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.math.BigDecimal;
import java.util.List;

@RestController
@RequestMapping("/api/shop/discovery")
public class BusinessDiscoveryController {

    private final IBusinessDiscoveryRepository discoveryRepository;

    public BusinessDiscoveryController(IBusinessDiscoveryRepository discoveryRepository) {
        this.discoveryRepository = discoveryRepository;
    }

    @GetMapping
    public Response<DiscoveryPage> discover(
            @RequestParam("entity") String entity,
            @RequestParam(name = "areas", required = false) List<String> areas,
            @RequestParam(name = "minPriceCents", required = false) Long minPriceCents,
            @RequestParam(name = "maxPriceCents", required = false) Long maxPriceCents,
            @RequestParam(name = "minAvgPriceCents", required = false) Long minAvgPriceCents,
            @RequestParam(name = "maxAvgPriceCents", required = false) Long maxAvgPriceCents,
            @RequestParam(name = "minRating", required = false) BigDecimal minRating,
            @RequestParam(name = "sort", defaultValue = "relevance") String sort,
            @RequestParam(name = "page", defaultValue = "1") int page,
            @RequestParam(name = "pageSize", defaultValue = "20") int pageSize,
            @RequestParam(name = "idsOnly", defaultValue = "false") boolean idsOnly,
            @RequestParam(name = "afterId", defaultValue = "0") long afterId,
            @RequestParam(name = "shopIds", required = false) List<Long> shopIds,
            @RequestParam(name = "packageIds", required = false) List<Long> packageIds) {
        return Response.success(discoveryRepository.discover(new DiscoveryQuery(entity, areas, minPriceCents,
                maxPriceCents, minAvgPriceCents, maxAvgPriceCents, minRating, sort, page, pageSize,
                idsOnly, afterId, shopIds, packageIds)));
    }

    @GetMapping("/snapshots")
    public Response<List<SearchDocumentEntity>> shopSnapshots(@RequestParam("shopIds") List<Long> shopIds) {
        return Response.success(discoveryRepository.shopSnapshots(shopIds));
    }
}
