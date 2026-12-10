package com.foodlife.business.infrastructure.dao;

import com.foodlife.business.domain.discovery.model.DiscoveryQuery;
import com.foodlife.business.infrastructure.dao.po.DiscoveryRow;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;

import java.util.List;

@Mapper
public interface IBusinessDiscoveryMapper {

    long count(@Param("query") DiscoveryQuery query);

    List<Long> findCandidateIds(@Param("query") DiscoveryQuery query, @Param("limit") int limit);

    List<DiscoveryRow> findDocuments(@Param("query") DiscoveryQuery query, @Param("limit") int limit,
                                    @Param("offset") long offset);
}
