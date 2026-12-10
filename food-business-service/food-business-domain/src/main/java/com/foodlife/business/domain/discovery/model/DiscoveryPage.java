package com.foodlife.business.domain.discovery.model;

import com.foodlife.business.domain.search.model.SearchDocumentEntity;

import java.util.List;

public record DiscoveryPage(List<SearchDocumentEntity> items, List<Long> ids, Long nextAfterId, long total) {
}
