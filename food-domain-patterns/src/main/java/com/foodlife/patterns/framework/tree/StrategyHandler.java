/*
 * SPDX-License-Identifier: Apache-2.0
 * Original author: Fuzhengwei bugstack.cn @小傅哥
 * Adapted from xfg-wrench 3.0.0 for Food Life Agent Platform.
 */
package com.foodlife.patterns.framework.tree;

public interface StrategyHandler<T, D, R> {

    StrategyHandler DEFAULT = (requestParameter, dynamicContext) -> null;

    R apply(T requestParameter, D dynamicContext) throws Exception;
}
