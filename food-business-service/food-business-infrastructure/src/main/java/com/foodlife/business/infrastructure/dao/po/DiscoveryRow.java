package com.foodlife.business.infrastructure.dao.po;

import lombok.Data;

@Data
public class DiscoveryRow {
    private Long id;
    private Long shopId;
    private String shopName;
    private Long categoryId;
    private String categoryName;
    private String area;
    private String address;
    private Long avgPrice;
    private Integer shopSold;
    private Integer comments;
    private Integer score;
    private String openHours;
    private Integer shopStatus;
    private String packageName;
    private String description;
    private Long price;
    private Long originalPrice;
    private Integer stock;
    private Integer packageSold;
    private Integer packageStatus;
    private String useRule;
}
