/*
 * SPDX-License-Identifier: Apache-2.0
 * Original author: Fuzhengwei bugstack.cn @小傅哥
 * Adapted from xfg-wrench 3.0.0 for Food Life Agent Platform.
 */
package com.foodlife.patterns.framework.link.model2.handler;

public interface ILogicHandler<T, D, R> {

    default R next(T requestParameter, D dynamicContext) {
        return null;
    }

    R apply(T requestParameter, D dynamicContext) throws Exception;
}
