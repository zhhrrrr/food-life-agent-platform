package com.foodlife.trade.api.dto;

public record NormalOrderPreviewResponseDTO(Long totalAmount, Long discountAmount, Long payAmount, Long userCouponId) {
}
