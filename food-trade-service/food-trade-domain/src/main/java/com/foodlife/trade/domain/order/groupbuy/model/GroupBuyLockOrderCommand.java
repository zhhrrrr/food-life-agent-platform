package com.foodlife.trade.domain.order.groupbuy.model;

import lombok.Data;

import java.io.Serializable;

@Data
public class GroupBuyLockOrderCommand implements Serializable {

    private Long userId;
    private Long packageId;
    private Integer quantity;
    private String requestId;
    private Long expectedUnitPrice;
    private boolean requirePositivePayAmount;
    private Long expectedActivityId;
    private String requestFingerprint;

    private String teamId;
}
