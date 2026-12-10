package com.foodlife.business.domain.discovery.model;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.List;
import java.util.Set;

public record DiscoveryQuery(
        String entity,
        List<String> areas,
        Long minPriceCents,
        Long maxPriceCents,
        Long minAvgPriceCents,
        Long maxAvgPriceCents,
        BigDecimal minRating,
        String sort,
        int page,
        int pageSize,
        boolean idsOnly,
        long afterId,
        List<Long> shopIds,
        List<Long> packageIds
) {
    public static final int MAX_BATCH_IDS = 500;
    private static final int MAX_PAGE_SIZE = 50;
    private static final Set<String> ENTITIES = Set.of("shop", "package");
    private static final Set<String> SORTS = Set.of("relevance", "sales_desc", "rating", "price_asc", "price_desc");

    public DiscoveryQuery {
        if (entity == null || !ENTITIES.contains(entity)) {
            throw new IllegalArgumentException("entity must be shop or package");
        }
        if (sort == null || !SORTS.contains(sort)) {
            throw new IllegalArgumentException("sort must be relevance, sales_desc, rating, price_asc or price_desc");
        }
        if (page < 1 || (idsOnly && page != 1)) {
            throw new IllegalArgumentException("page must be positive and equal to 1 in candidate mode");
        }
        int maxPageSize = idsOnly ? MAX_BATCH_IDS : MAX_PAGE_SIZE;
        if (pageSize < 1 || pageSize > maxPageSize) {
            throw new IllegalArgumentException("pageSize must be between 1 and " + maxPageSize);
        }
        if (afterId < 0 || (!idsOnly && afterId != 0)) {
            throw new IllegalArgumentException("afterId must be nonnegative and is only supported in candidate mode");
        }
        validatePriceBounds(minPriceCents, maxPriceCents, "price");
        validatePriceBounds(minAvgPriceCents, maxAvgPriceCents, "average price");
        if (minRating != null && (minRating.signum() < 0 || minRating.compareTo(BigDecimal.valueOf(5)) > 0)) {
            throw new IllegalArgumentException("minRating must be between 0 and 5");
        }
        areas = areas == null ? List.of() : areas;
        if (areas.size() > 20 || areas.stream().anyMatch(area ->
                area == null || area.isBlank() || area.strip().length() > 64)) {
            throw new IllegalArgumentException("areas must contain up to 20 values of 1 to 64 characters");
        }
        areas = areas.stream().map(String::strip).distinct().toList();
        shopIds = normalizeIds(shopIds, "shopIds");
        packageIds = normalizeIds(packageIds, "packageIds");
        if (entity.equals("shop") && !packageIds.isEmpty()) {
            throw new IllegalArgumentException("packageIds requires entity=package");
        }
    }

    public boolean isPackageEntity() {
        return "package".equals(entity);
    }

    public long offset() {
        return (page - 1L) * pageSize;
    }

    public Integer minScore() {
        if (minRating == null) {
            return null;
        }
        if (minRating.signum() == 0) {
            return 0;
        }
        // Every positive rating below the first stored tenth has the same integer threshold.
        return minRating.max(BigDecimal.valueOf(1, 1)).movePointRight(1)
                .setScale(0, RoundingMode.CEILING).intValueExact();
    }

    private static void validatePriceBounds(Long min, Long max, String label) {
        if ((min != null && min < 0) || (max != null && max < 0) || (min != null && max != null && min > max)) {
            throw new IllegalArgumentException(label + " bounds must be nonnegative and ordered");
        }
    }

    private static List<Long> normalizeIds(List<Long> ids, String name) {
        if (ids == null) {
            return List.of();
        }
        if (ids.size() > MAX_BATCH_IDS || ids.stream().anyMatch(id -> id == null || id <= 0)) {
            throw new IllegalArgumentException(name + " must contain up to " + MAX_BATCH_IDS + " positive IDs");
        }
        return ids.stream().distinct().toList();
    }
}
