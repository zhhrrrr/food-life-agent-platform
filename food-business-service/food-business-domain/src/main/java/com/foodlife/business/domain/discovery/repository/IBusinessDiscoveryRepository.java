package com.foodlife.business.domain.discovery.repository;

import com.foodlife.business.domain.discovery.model.DiscoveryPage;
import com.foodlife.business.domain.discovery.model.DiscoveryQuery;
import com.foodlife.business.domain.search.model.SearchDocumentEntity;

import java.util.List;

public interface IBusinessDiscoveryRepository {
    DiscoveryPage discover(DiscoveryQuery query);

    List<SearchDocumentEntity> shopSnapshots(List<Long> shopIds);
}
