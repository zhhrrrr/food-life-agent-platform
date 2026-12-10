package com.foodlife.business.infrastructure.repository;

import com.foodlife.business.domain.discovery.model.DiscoveryPage;
import com.foodlife.business.domain.discovery.model.DiscoveryQuery;
import com.foodlife.business.domain.discovery.repository.IBusinessDiscoveryRepository;
import com.foodlife.business.domain.search.model.SearchDocumentEntity;
import com.foodlife.business.infrastructure.dao.IBusinessDiscoveryMapper;
import com.foodlife.business.infrastructure.dao.po.DiscoveryRow;
import org.springframework.stereotype.Repository;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.util.StringUtils;

import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.stream.Collectors;

@Repository
public class BusinessDiscoveryRepository implements IBusinessDiscoveryRepository {

    private final IBusinessDiscoveryMapper mapper;

    public BusinessDiscoveryRepository(IBusinessDiscoveryMapper mapper) {
        this.mapper = mapper;
    }

    @Override
    @Transactional(readOnly = true)
    public DiscoveryPage discover(DiscoveryQuery query) {
        long total = mapper.count(query);
        if (query.offset() >= total) {
            return new DiscoveryPage(List.of(), List.of(), null, total);
        }
        if (query.idsOnly()) {
            List<Long> ids = mapper.findCandidateIds(query, query.pageSize() + 1);
            boolean hasMore = ids.size() > query.pageSize();
            List<Long> pageIds = hasMore ? List.copyOf(ids.subList(0, query.pageSize())) : ids;
            Long nextAfterId = hasMore ? pageIds.get(pageIds.size() - 1) : null;
            return new DiscoveryPage(List.of(), pageIds, nextAfterId, total);
        }
        List<DiscoveryRow> rows = mapper.findDocuments(query, query.pageSize(), query.offset());
        List<SearchDocumentEntity> items = rows.stream().map(row -> toDocument(row, query.isPackageEntity())).toList();
        return new DiscoveryPage(items, rows.stream().map(DiscoveryRow::getId).toList(), null, total);
    }

    @Override
    public List<SearchDocumentEntity> shopSnapshots(List<Long> shopIds) {
        if (shopIds == null || shopIds.isEmpty()) {
            throw new IllegalArgumentException("shopIds must contain at least one positive ID");
        }
        DiscoveryQuery query = new DiscoveryQuery("shop", null, null, null, null, null, null,
                "relevance", 1, 1, false, 0, shopIds, null);
        return mapper.findDocuments(query, query.shopIds().size(), 0).stream()
                .map(row -> toDocument(row, false))
                .toList();
    }

    private SearchDocumentEntity toDocument(DiscoveryRow row, boolean packageEntity) {
        var metadata = new LinkedHashMap<String, Object>();
        metadata.put("shopId", row.getShopId());
        metadata.put("shopName", row.getShopName());
        metadata.put("categoryId", row.getCategoryId());
        metadata.put("categoryName", row.getCategoryName());
        metadata.put("area", row.getArea());
        metadata.put("address", row.getAddress());
        metadata.put("avgPrice", row.getAvgPrice());
        metadata.put("shopSold", row.getShopSold());
        metadata.put("comments", row.getComments());
        metadata.put("score", row.getScore());
        metadata.put("openHours", row.getOpenHours());
        metadata.put("shopStatus", row.getShopStatus());

        SearchDocumentEntity document = new SearchDocumentEntity();
        if (packageEntity) {
            metadata.put("packageId", row.getId());
            metadata.put("packageName", row.getPackageName());
            metadata.put("price", row.getPrice());
            metadata.put("originalPrice", row.getOriginalPrice());
            metadata.put("stock", row.getStock());
            metadata.put("sold", row.getPackageSold());
            metadata.put("status", row.getPackageStatus());
            metadata.put("packageStatus", row.getPackageStatus());
            metadata.put("useRule", row.getUseRule());
            document.setId("package-" + row.getId());
            document.setTitle(row.getPackageName());
            document.setContent(joinText(row.getPackageName(), row.getDescription(), row.getUseRule(),
                    row.getShopName(), row.getCategoryName(), row.getArea(), row.getAddress()));
            document.setSource("food_package_index");
            document.setCategory("meal_package");
        } else {
            metadata.put("sold", row.getShopSold());
            metadata.put("status", row.getShopStatus());
            document.setId("shop-" + row.getId());
            document.setTitle(row.getShopName());
            document.setContent(joinText(row.getShopName(), row.getCategoryName(), row.getArea(),
                    row.getAddress(), row.getOpenHours()));
            document.setSource("food_shop_index");
            document.setCategory(row.getCategoryName());
        }
        document.setMetadata(metadata);
        return document;
    }

    private String joinText(String... values) {
        return Arrays.stream(values).filter(StringUtils::hasText).collect(Collectors.joining(" "));
    }
}
